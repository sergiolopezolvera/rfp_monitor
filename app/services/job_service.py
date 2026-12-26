"""Job queue stored in the application database.

Works with any number of workers, in one process or many, on Postgres or SQLite. Two
unique columns do the locking, so no database-specific features are needed:

- ``active_key`` ("source:action") is set while a job is queued or running: the same
  action cannot be queued twice for a source.
- ``running_source_id`` is set while a job runs: a source never has two jobs running, so
  site pauses are respected and no posting is analyzed (and paid for) twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.logger import logger
from app.models import Job
from app.utils.time import utcnow

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
ACTIVE_STATUSES = (QUEUED, RUNNING)

# A worker refreshes its jobs every few seconds; after this long without news the
# process is gone (restart, crash) and the job goes back to the queue.
STALE_AFTER_SECONDS = 120
# A job that keeps killing its process must not come back forever.
MAX_ATTEMPTS = 5

_RELEASED = {"active_key": None, "running_source_id": None}


@dataclass(frozen=True)
class SourceJobs:
    active: list[Job]
    last_finished: Job | None


def enqueue_job(db: Session, *, source_id: int, action: str, requested_value: int | None) -> tuple[Job, bool]:
    """Add a job; returns the existing one if that action is already queued or running.

    ``requested_value`` is the item (or page) limit; ``None`` means everything waiting.
    """
    key = f"{source_id}:{action}"
    for _ in range(3):
        existing = db.scalar(select(Job).where(Job.active_key == key))
        if existing is not None:
            return existing, False
        job = Job(source_id=source_id, action=action, requested_value=requested_value, status=QUEUED, active_key=key)
        db.add(job)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # Queued by someone else in the meantime: look it up.
            continue
        return job, True
    raise RuntimeError(f"Could not queue {action} for source {source_id}")


def claim_next_job(db: Session, worker_id: str) -> int | None:
    """Take the oldest queued job whose source is free, and return its id."""
    busy_sources = select(Job.running_source_id).where(Job.running_source_id.is_not(None))
    candidates = db.execute(
        select(Job.id, Job.source_id)
        .where(Job.status == QUEUED, Job.source_id.not_in(busy_sources))
        .order_by(Job.id.asc())
        .limit(50)
    ).all()
    db.rollback()

    for job_id, source_id in candidates:
        now = utcnow()
        try:
            claimed = db.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == QUEUED)
                .values(
                    status=RUNNING,
                    running_source_id=source_id,
                    worker_id=worker_id,
                    attempts=Job.attempts + 1,
                    started_at=func.coalesce(Job.started_at, now),
                    heartbeat_at=now,
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            db.commit()
        except IntegrityError:
            db.rollback()  # Another worker just started a job for this source.
            continue
        if claimed:
            return job_id
    return None


def _update_owned(db: Session, job_id: int, worker_id: str, values: dict[str, Any]) -> bool:
    """Change a running job only while this worker still owns it."""
    changed = db.execute(
        update(Job)
        .where(Job.id == job_id, Job.worker_id == worker_id, Job.status == RUNNING)
        .values(values)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.commit()
    return bool(changed)


def report_progress(db: Session, job_id: int, worker_id: str, *, done: int, total: int) -> bool:
    return _update_owned(
        db, job_id, worker_id, {"progress_done": done, "progress_total": total, "heartbeat_at": utcnow()}
    )


def is_stop_requested(db: Session, job_id: int, worker_id: str) -> bool:
    """True when the user pressed Stop or the job now belongs to another worker."""
    row = db.execute(select(Job.cancel_requested, Job.worker_id, Job.status).where(Job.id == job_id)).first()
    db.rollback()
    return row is None or row.cancel_requested or row.worker_id != worker_id or row.status != RUNNING


def finish_job(db: Session, job_id: int, worker_id: str, *, status: str, message: str) -> bool:
    return _update_owned(
        db, job_id, worker_id,
        {"status": status, "message": message[:2000], "finished_at": utcnow(), **_RELEASED},
    )


def requeue_job(db: Session, job_id: int, worker_id: str) -> bool:
    """Put a job back because this process is shutting down; it does not count as an attempt."""
    return _update_owned(
        db, job_id, worker_id,
        {
            "status": QUEUED, "running_source_id": None, "worker_id": None,
            "heartbeat_at": None, "attempts": Job.attempts - 1,
        },
    )


def heartbeat(db: Session, worker_ids: list[str]) -> None:
    if not worker_ids:
        return
    db.execute(
        update(Job)
        .where(Job.status == RUNNING, Job.worker_id.in_(worker_ids))
        .values(heartbeat_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    db.commit()


def recover_stale_jobs(db: Session, *, stale_after_seconds: int = STALE_AFTER_SECONDS) -> int:
    """Requeue jobs whose process disappeared. Finished postings are not repeated."""
    cutoff = utcnow() - timedelta(seconds=stale_after_seconds)
    stale = db.execute(
        select(Job.id, Job.worker_id, Job.attempts, Job.cancel_requested)
        .where(Job.status == RUNNING, Job.heartbeat_at < cutoff)
    ).all()
    db.rollback()

    recovered = 0
    for job_id, worker_id, attempts, cancel_requested in stale:
        if cancel_requested:
            values = {"status": CANCELLED, "message": "Stopped.", "finished_at": utcnow(), **_RELEASED}
        elif attempts >= MAX_ATTEMPTS:
            message = f"Interrupted {attempts} times, so it was not started again. Check the server logs."
            values = {"status": FAILED, "message": message, "finished_at": utcnow(), **_RELEASED}
        else:
            values = {"status": QUEUED, "running_source_id": None, "worker_id": None, "heartbeat_at": None}
        changed = db.execute(
            update(Job)
            .where(
                Job.id == job_id, Job.worker_id == worker_id, Job.status == RUNNING, Job.heartbeat_at < cutoff
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        if changed:
            recovered += 1
            logger.warning("Job %s lost its worker (attempt %s): now %s.", job_id, attempts, values["status"])
    return recovered


def request_cancel(db: Session, job_id: int) -> bool:
    """Drop a queued job at once, or ask a running one to stop after its current posting."""
    dropped = db.execute(
        update(Job)
        .where(Job.id == job_id, Job.status == QUEUED)
        .values(status=CANCELLED, message="Removed from the queue.", finished_at=utcnow(), **_RELEASED)
        .execution_options(synchronize_session=False)
    ).rowcount
    asked = 0
    if not dropped:
        asked = db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == RUNNING)
            .values(cancel_requested=True)
            .execution_options(synchronize_session=False)
        ).rowcount
    db.commit()
    return bool(dropped or asked)


def list_active_jobs(db: Session) -> list[Job]:
    return list(
        db.scalars(
            select(Job).options(selectinload(Job.source)).where(Job.status.in_(ACTIVE_STATUSES)).order_by(Job.id.asc())
        ).all()
    )


def jobs_by_source(db: Session) -> dict[int, SourceJobs]:
    active: dict[int, list[Job]] = {}
    for job in list_active_jobs(db):
        active.setdefault(job.source_id, []).append(job)

    latest_ids = select(func.max(Job.id)).where(Job.status.not_in(ACTIVE_STATUSES)).group_by(Job.source_id)
    finished = {job.source_id: job for job in db.scalars(select(Job).where(Job.id.in_(latest_ids))).all()}

    return {
        source_id: SourceJobs(active=active.get(source_id, []), last_finished=finished.get(source_id))
        for source_id in active.keys() | finished.keys()
    }

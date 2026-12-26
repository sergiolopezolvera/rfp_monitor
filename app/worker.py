"""Runs queued jobs in background threads.

The web app starts a ``WorkerPool`` with itself. On a server with room for more, start
extra processes with ``python main.py worker``: they share the queue through the database.
"""

from __future__ import annotations

import os
import socket
import threading
import uuid
from time import monotonic

from sqlalchemy.orm import Session, sessionmaker

from app.logger import logger
from app.models import Job
from app.services import job_service
from app.services.progress import monitored_by
from app.web.actions import run_source_action

POLL_SECONDS = 2.0
HEARTBEAT_SECONDS = 15.0
# Progress and Stop go through the database; once a second is plenty.
MONITOR_INTERVAL_SECONDS = 1.0
# "Everything waiting" for actions that need a number.
ALL_ITEMS = 100_000


class JobMonitor:
    """Saves the progress of one job and tells its loop when to stop."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        job_id: int,
        worker_id: str,
        *,
        already_done: int,
        shutdown: threading.Event,
    ) -> None:
        self._session_factory = session_factory
        self._job_id = job_id
        self._worker_id = worker_id
        self._already_done = already_done
        self._shutdown = shutdown
        self._last_update = 0.0
        self._last_check = 0.0
        self.stopped = False

    def update(self, done: int, total: int, *, force: bool = False) -> None:
        if not force and monotonic() - self._last_update < MONITOR_INTERVAL_SECONDS:
            return
        self._last_update = monotonic()
        try:
            with self._session_factory() as db:
                job_service.report_progress(
                    db, self._job_id, self._worker_id,
                    done=self._already_done + done, total=self._already_done + total,
                )
        except Exception:
            # Losing one progress update must not break the job itself.
            logger.exception("Could not save the progress of job %s", self._job_id)

    def should_stop(self) -> bool:
        if self._shutdown.is_set():
            self.stopped = True
        elif not self.stopped and monotonic() - self._last_check >= MONITOR_INTERVAL_SECONDS:
            self._last_check = monotonic()
            try:
                with self._session_factory() as db:
                    self.stopped = job_service.is_stop_requested(db, self._job_id, self._worker_id)
            except Exception:
                logger.exception("Could not check whether job %s should stop", self._job_id)
        return self.stopped


class WorkerPool:
    def __init__(self, session_factory: sessionmaker[Session], *, threads: int = 3) -> None:
        self._session_factory = session_factory
        self._shutdown = threading.Event()
        name = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._worker_ids = [f"{name}:{index}" for index in range(max(1, threads))]
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        targets = [(self._work_loop, (worker_id,)) for worker_id in self._worker_ids]
        targets.append((self._housekeeping_loop, ()))
        # Daemon threads: a slow site must not keep the process alive after shutdown.
        self._threads = [threading.Thread(target=target, args=args, daemon=True) for target, args in targets]
        for thread in self._threads:
            thread.start()
        logger.info("Job worker started with %s threads.", len(self._worker_ids))

    def stop(self, timeout: float = 20.0) -> None:
        """Let each job finish its current posting and go back to the queue.

        A job that does not get there in time is requeued later by another worker, once
        its heartbeat is old enough.
        """
        self._shutdown.set()
        deadline = monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - monotonic()))
        logger.info("Job worker stopped.")

    def run_pending(self) -> int:
        """Run what is queued in this thread and return the number of jobs (used by tests)."""
        count = 0
        while self._run_next(self._worker_ids[0]):
            count += 1
        return count

    # ------------------------------------------------------------------ loops

    def _work_loop(self, worker_id: str) -> None:
        while not self._shutdown.is_set():
            try:
                worked = self._run_next(worker_id)
            except Exception:
                logger.exception("Job worker %s hit an unexpected error", worker_id)
                worked = False
            if not worked:
                self._shutdown.wait(POLL_SECONDS)

    def _housekeeping_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                with self._session_factory() as db:
                    job_service.heartbeat(db, self._worker_ids)
                    job_service.recover_stale_jobs(db)
            except Exception:
                logger.exception("Job housekeeping failed; it will be tried again")
            self._shutdown.wait(HEARTBEAT_SECONDS)

    # ------------------------------------------------------------------ one job

    def _run_next(self, worker_id: str) -> bool:
        with self._session_factory() as db:
            job_id = job_service.claim_next_job(db, worker_id)
        if job_id is None:
            return False

        status, message, interrupted = self._execute(job_id, worker_id)
        with self._session_factory() as db:
            if interrupted:
                job_service.requeue_job(db, job_id, worker_id)
            else:
                job_service.finish_job(db, job_id, worker_id, status=status, message=message)
        logger.info("Job %s: %s. %s", job_id, "requeued" if interrupted else status, message)
        return True

    def _execute(self, job_id: int, worker_id: str) -> tuple[str, str, bool]:
        """Return (status, message, interrupted by shutdown)."""
        with self._session_factory() as db:
            job = db.get(Job, job_id)
            source_name, action = job.source.name, job.action
            requested, done_before = job.requested_value, job.progress_done

        # Listings are read again from the start; for postings, only what is left counts.
        resumes = action != "ingest_feed"
        already_done = done_before if resumes else 0
        value = ALL_ITEMS if requested is None else requested - already_done
        if value <= 0:
            return job_service.DONE, "Finished.", False

        logger.info("Job %s: running %s for %s (limit %s).", job_id, action, source_name, value)
        monitor = JobMonitor(
            self._session_factory, job_id, worker_id, already_done=already_done, shutdown=self._shutdown
        )
        try:
            with self._session_factory() as db, monitored_by(monitor):
                message, level = run_source_action(db, source_name, action, value)
        except Exception as exc:
            logger.exception("Job %s (%s/%s) failed", job_id, source_name, action)
            return job_service.FAILED, f"{type(exc).__name__}: {exc}"[:500], False

        if monitor.stopped:
            with self._session_factory() as db:
                cancelled = db.get(Job, job_id).cancel_requested
            return job_service.CANCELLED, f"Stopped. {message}", self._shutdown.is_set() and not cancelled
        return (job_service.FAILED if level == "error" else job_service.DONE), message, False

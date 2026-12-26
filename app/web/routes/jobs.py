from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.services.job_service import enqueue_job, list_active_jobs, request_cancel
from app.web.dependencies import get_db
from app.web.queries import count_postings_to_recheck, list_sources_with_counts

router = APIRouter()


def redirect_to_sources(message: str, level: str = "success") -> RedirectResponse:
    return RedirectResponse(url=f"/sources?{urlencode({'message': message, 'level': level})}", status_code=303)


@router.get("/jobs/active")
def active_jobs(db: Session = Depends(get_db)):
    """Progress of queued and running jobs, polled by the Sources page."""
    return {
        "jobs": [
            {
                "id": job.id,
                "source": job.source.name,
                "action": job.action,
                "status": job.status,
                "done": job.progress_done,
                "total": job.progress_total,
                "stopping": job.cancel_requested,
            }
            for job in list_active_jobs(db)
        ]
    }


@router.post("/jobs/analyze-all")
def analyze_all(request: Request, db: Session = Depends(get_db)):
    waiting = [source for source in list_sources_with_counts(db) if source.pending_analysis]
    if not waiting:
        return redirect_to_sources("No postings are waiting for analysis.", "info")

    queued = [enqueue_job(db, source_id=source.id, action="analyze", requested_value=None)[1] for source in waiting]
    if not any(queued):
        return redirect_to_sources("Every source with postings waiting is already being analyzed.", "info")
    total = sum(source.pending_analysis for source in waiting)
    return redirect_to_sources(f"Analyzing {total} postings from {len(waiting)} sources in the background.")


@router.post("/jobs/recheck-open")
def recheck_open(db: Session = Depends(get_db)):
    """Analyze again the open postings that were judged by older rules."""
    counts = count_postings_to_recheck(db)
    if not counts:
        return redirect_to_sources("Every open posting was already analyzed with the current rules.", "info")
    queued = [enqueue_job(db, source_id=source_id, action="recheck", requested_value=None)[1] for source_id in counts]
    if not any(queued):
        return redirect_to_sources("The open postings are already being checked again.", "info")
    return redirect_to_sources(f"Checking {sum(counts.values())} open postings again in the background.")


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: int, db: Session = Depends(get_db)):
    if request_cancel(db, job_id):
        return redirect_to_sources("Stopping. A running job ends after the posting it is working on.", "info")
    return redirect_to_sources("That job had already finished.", "info")

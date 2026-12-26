from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.repositories.sources import get_source_by_name
from app.services.job_service import enqueue_job, jobs_by_source
from app.web.actions import ActionFieldConfig, get_source_action_config
from app.web.dependencies import get_db, get_flash, templates
from app.web.labels import action_label, source_label
from app.web.queries import count_postings_to_recheck, list_sources_with_counts
from app.web.routes.jobs import redirect_to_sources

router = APIRouter()

# The button has no number field: it re-checks every open posting of the source.
RECHECK_FIELD = ActionFieldConfig(max_value=100_000)


@router.get("/sources")
def sources_page(request: Request, db: Session = Depends(get_db)):
    sources = list_sources_with_counts(db)
    action_configs = {source.name: get_source_action_config(source.name) for source in sources}
    return templates.TemplateResponse(
        request=request,
        name="sources.html",
        context={
            "sources": sources,
            "action_configs": action_configs,
            "jobs": jobs_by_source(db),
            "total_pending_analysis": sum(source.pending_analysis for source in sources),
            "to_recheck": count_postings_to_recheck(db),
            "flash": get_flash(request),
            "active_nav": "sources",
        },
    )


@router.post("/sources/{source_name}/actions/{action}")
def queue_action(
    source_name: str,
    action: str,
    limit: int = Form(default=10),
    pages: int = Form(default=5),
    db: Session = Depends(get_db),
):
    """Queue the action; a background worker runs it (see app/worker.py)."""
    config = get_source_action_config(source_name)
    source = get_source_by_name(db, source_name)
    fields = {} if config is None else {
        "ingest_feed": config.ingest_field,
        "fetch_details": config.fetch_field,
        "analyze": config.analyze_field,
        "recheck": RECHECK_FIELD,
    }
    field = fields.get(action)
    if source is None or field is None:
        raise HTTPException(status_code=404, detail="Unknown source or action")

    value = pages if field.name == "pages" else limit
    value = min(max(value, field.min_value), field.max_value)
    _, created = enqueue_job(db, source_id=source.id, action=action, requested_value=value)

    name = f"{source_label(source_name)} — “{action_label(action)}”"
    if created:
        return redirect_to_sources(f"{name} is in the queue. You can leave this page; it keeps running.")
    return redirect_to_sources(f"{name} is already queued or running.", "info")

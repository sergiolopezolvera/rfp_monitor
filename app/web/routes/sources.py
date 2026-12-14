from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.logger import logger
from app.web.actions import get_source_action_config, run_source_action
from app.web.dependencies import get_db, get_flash, templates
from app.web.labels import source_label
from app.web.queries import list_sources_with_counts

router = APIRouter()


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
            "flash": get_flash(request),
            "active_nav": "sources",
        },
    )


@router.post("/sources/{source_name}/actions/{action}")
def run_action(
    request: Request,
    source_name: str,
    action: str,
    limit: int = Form(default=10),
    pages: int = Form(default=5),
    db: Session = Depends(get_db),
):
    try:
        value = pages if source_name == "chiefs_of_ontario" and action == "ingest_feed" else limit
        message, level = run_source_action(db, source_name, action, value)
    except Exception as exc:
        logger.exception("Source action %s/%s failed", source_name, action)
        step = {"ingest_feed": "Find new", "fetch_details": "Read details", "analyze": "Analyze fit"}.get(action, action)
        reason = f"{type(exc).__name__}: {exc}"
        if len(reason) > 500:
            reason = reason[:500] + "…"
        message = f"{source_label(source_name)} — “{step}” stopped. Reason: {reason} (Full details in data/logs/app.log.)"
        level = "error"

    query_string = urlencode({"message": message, "level": level})
    return RedirectResponse(url=f"/sources?{query_string}", status_code=303)


@router.get("/sources/bidsandtenders/diagnose")
def diagnose_bidsandtenders(db: Session = Depends(get_db)) -> JSONResponse:
    """Read-only check of the Bids & Tenders listing, as seen from this server.

    Fetches the first page of the all-organizations search and of the fallback
    portal and reports what came back. Nothing is saved.
    """
    from collections import Counter

    from app.models import Opportunity
    from app.repositories.opportunities import list_opportunities_for_detail_fetch
    from app.repositories.sources import get_source_by_name
    from app.sources.bidsandtenders import BidsAndTendersConnector

    report: dict = {}
    with BidsAndTendersConnector(request_delay=0, max_attempts=1) as connector:
        search: dict = {"url": connector._search_page_url(0, 25)}
        try:
            response = connector._send("GET", search["url"], headers=connector._html_headers())
            html = response.text
            search.update(
                status=response.status_code,
                final_url=str(response.url),
                content_type=response.headers.get("content-type"),
                length=len(html),
            )
            records, total = connector._parse_search_html(html, str(response.url))
            items = [connector._search_record_to_item(r) for r in records]
            search.update(
                total=total,
                rows=len(items),
                with_organization=sum(1 for i in items if i.organization),
                with_closing=sum(1 for i in items if i.closing_date),
                sample=[
                    {
                        "title": i.title,
                        "organization": i.organization,
                        "closing": i.closing_date.isoformat() if i.closing_date else None,
                        "url": str(i.url),
                    }
                    for i in items[:3]
                ],
            )
            marker = html.find("/Tender/Detail/")
            start = max(marker - 1500, 0) if marker >= 0 else 0
            search["html_excerpt"] = html[start : start + 3000]
        except Exception as exc:
            search["error"] = f"{type(exc).__name__}: {exc}"[:1000]
        report["search"] = search

        portal: dict = {"url": connector.landing_url}
        try:
            data = connector._request_search_page(page_num=1, page_size=25)
            portal.update(rows=len(data.get("tenders") or []), total=data.get("totalCount"))
        except Exception as exc:
            portal["error"] = f"{type(exc).__name__}: {exc}"[:1000]
        report["portal"] = portal

    source = get_source_by_name(db, "bidsandtenders")
    if source is not None:
        statuses = Counter(
            db.scalars(select(Opportunity.status).where(Opportunity.source_id == source.id)).all()
        )
        selectable = list_opportunities_for_detail_fetch(db, source_id=source.id, limit=500)
        report["database"] = {
            "statuses": dict(statuses),
            "selectable_for_read_details": len(selectable),
        }
    return JSONResponse(report)

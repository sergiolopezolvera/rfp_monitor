from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from app.models import LLMAnalysis, Opportunity, ScrapeRun, Source
from app.repositories.opportunities import still_open_condition
from app.services.analysis_service import outdated_open_postings
from app.services.scrape_service import MERX_DETAIL_MAX_AGE_DAYS
from app.utils.time import utcnow

PAGE_SIZE = 25
PENDING_DETAIL_STATUSES = {"discovered", "detail_error", "detail_blocked"}


def _pending_details_condition():
    """Postings that "Read details" would still pick up (needs Source joined).

    MERX leaves out notices that need a login and those found too long ago.
    """
    merx_cutoff = utcnow() - timedelta(days=MERX_DETAIL_MAX_AGE_DAYS)
    return and_(
        Opportunity.status.in_(PENDING_DETAIL_STATUSES),
        or_(
            Source.name != "merx",
            and_(Opportunity.status != "detail_blocked", Opportunity.created_at >= merx_cutoff),
        ),
    )


@dataclass(frozen=True)
class DashboardStats:
    total_opportunities: int
    by_source: list[tuple[str, int]]
    by_status: list[tuple[str, int]]
    analyzed_count: int
    unanalyzed_count: int
    fit_score_counts: list[tuple[int | None, int]]
    closing_soon: list[Opportunity]
    open_fit_count: int = 0
    not_fit_count: int = 0
    pending_details: int = 0
    pending_analysis: int = 0


@dataclass(frozen=True)
class SourceListRow:
    id: int
    name: str
    base_url: str | None
    is_active: bool
    opportunity_count: int
    analyzed_count: int
    status_counts: list[tuple[str, int]]
    last_scrape_run: SourceRunSummary | None
    last_fetch_run: SourceRunSummary | None
    pending_details: int = 0
    pending_analysis: int = 0


@dataclass(frozen=True)
class SourceRunSummary:
    status: str
    run_at: datetime | None
    requested_value: int | None
    requested_unit: str | None
    items_found: int
    items_inserted: int
    items_updated: int
    items_failed: int
    error: str | None = None
    extra: dict | None = None

    @property
    def failed(self) -> bool:
        return self.status == "error"

    @property
    def mostly_failed(self) -> bool:
        """The run finished, but at least half of its postings could not be read."""
        return not self.failed and self.items_failed > 0 and self.items_failed >= self.items_updated

    @property
    def stopped_early(self) -> bool:
        return bool((self.extra or {}).get("stopped_early"))


@dataclass(frozen=True)
class OpportunityListRow:
    opportunity: Opportunity
    source: Source
    latest_analysis: LLMAnalysis | None


@dataclass(frozen=True)
class OpportunityPage:
    items: list[OpportunityListRow]
    page: int
    page_size: int
    total_items: int
    total_pages: int


def _latest_analysis_join():
    latest_analysis_sq = (
        select(
            LLMAnalysis.opportunity_id.label("opportunity_id"),
            func.max(LLMAnalysis.id).label("latest_analysis_id"),
        )
        .group_by(LLMAnalysis.opportunity_id)
        .subquery()
    )
    latest_analysis = aliased(LLMAnalysis)
    return latest_analysis_sq, latest_analysis


def get_dashboard_stats(db: Session) -> DashboardStats:
    latest_analysis_sq, latest_analysis = _latest_analysis_join()
    today = date.today()
    soon_cutoff = today + timedelta(days=14)

    total_opportunities = db.scalar(select(func.count(Opportunity.id))) or 0

    by_source = list(
        db.execute(
            select(Source.name, func.count(Opportunity.id))
            .select_from(Source)
            .outerjoin(Opportunity, Opportunity.source_id == Source.id)
            .group_by(Source.id, Source.name)
            .order_by(func.count(Opportunity.id).desc(), Source.name.asc())
        ).all()
    )

    by_status = list(
        db.execute(
            select(Opportunity.status, func.count(Opportunity.id))
            .group_by(Opportunity.status)
            .order_by(func.count(Opportunity.id).desc(), Opportunity.status.asc())
        ).all()
    )

    analyzed_count = db.scalar(
        select(func.count(Opportunity.id))
        .select_from(Opportunity)
        .join(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
    ) or 0
    unanalyzed_count = total_opportunities - analyzed_count

    fit_score_counts = list(
        db.execute(
            select(latest_analysis.fit_score, func.count(Opportunity.id))
            .select_from(Opportunity)
            .join(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
            .join(latest_analysis, latest_analysis.id == latest_analysis_sq.c.latest_analysis_id)
            .where(latest_analysis.fit_score.is_not(None), latest_analysis.is_fit.is_not(False))
            .group_by(latest_analysis.fit_score)
            .order_by(latest_analysis.fit_score.desc())
        ).all()
    )

    def _count_latest(*conditions) -> int:
        return db.scalar(
            select(func.count(Opportunity.id))
            .select_from(Opportunity)
            .join(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
            .join(latest_analysis, latest_analysis.id == latest_analysis_sq.c.latest_analysis_id)
            .where(*conditions)
        ) or 0

    open_fit_count = _count_latest(latest_analysis.is_fit.is_(True), still_open_condition())
    not_fit_count = _count_latest(latest_analysis.is_fit.is_(False))

    pending_details = db.scalar(
        select(func.count(Opportunity.id))
        .join(Source, Source.id == Opportunity.source_id)
        .where(_pending_details_condition())
    ) or 0
    pending_analysis = db.scalar(
        select(func.count(Opportunity.id))
        .outerjoin(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
        .where(Opportunity.status == "detail_fetched", latest_analysis_sq.c.opportunity_id.is_(None))
    ) or 0

    closing_soon = list(
        db.scalars(
            select(Opportunity)
            .options(selectinload(Opportunity.source))
            .where(
                Opportunity.closing_date.is_not(None),
                Opportunity.closing_date >= today,
                Opportunity.closing_date <= soon_cutoff,
            )
            .order_by(Opportunity.closing_date.asc(), Opportunity.id.asc())
            .limit(10)
        ).all()
    )

    return DashboardStats(
        total_opportunities=total_opportunities,
        by_source=by_source,
        by_status=by_status,
        analyzed_count=analyzed_count,
        unanalyzed_count=unanalyzed_count,
        fit_score_counts=fit_score_counts,
        closing_soon=closing_soon,
        open_fit_count=open_fit_count,
        not_fit_count=not_fit_count,
        pending_details=pending_details,
        pending_analysis=pending_analysis,
    )


def count_postings_to_recheck(db: Session) -> dict[int, int]:
    """Open postings per source whose latest analysis used older rules."""
    postings = outdated_open_postings().order_by(None).subquery()
    return dict(db.execute(select(postings.c.source_id, func.count()).group_by(postings.c.source_id)).all())


def list_sources_with_counts(db: Session) -> list[SourceListRow]:
    latest_analysis_sq, _ = _latest_analysis_join()
    rows = db.execute(
        select(
            Source.id,
            Source.name,
            Source.base_url,
            Source.is_active,
            func.count(func.distinct(Opportunity.id)).label("opportunity_count"),
            func.count(func.distinct(latest_analysis_sq.c.opportunity_id)).label("analyzed_count"),
        )
        .select_from(Source)
        .outerjoin(Opportunity, Opportunity.source_id == Source.id)
        .outerjoin(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
        .group_by(Source.id)
        .order_by(Source.name.asc())
    ).all()

    status_rows = db.execute(
        select(Source.id, Opportunity.status, func.count(Opportunity.id))
        .select_from(Source)
        .outerjoin(Opportunity, Opportunity.source_id == Source.id)
        .where(Opportunity.status.is_not(None))
        .group_by(Source.id, Opportunity.status)
        .order_by(Source.id.asc(), func.count(Opportunity.id).desc(), Opportunity.status.asc())
    ).all()

    status_counts_by_source: dict[int, list[tuple[str, int]]] = {}
    for source_id, status, count in status_rows:
        status_counts_by_source.setdefault(source_id, []).append((status, count))

    pending_details_by_source = dict(
        db.execute(
            select(Opportunity.source_id, func.count(Opportunity.id))
            .join(Source, Source.id == Opportunity.source_id)
            .where(_pending_details_condition())
            .group_by(Opportunity.source_id)
        ).all()
    )

    # Same rule as the analysis service: postings that were read but never analyzed.
    pending_analysis_by_source = dict(
        db.execute(
            select(Opportunity.source_id, func.count(Opportunity.id))
            .outerjoin(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
            .where(Opportunity.status == "detail_fetched", latest_analysis_sq.c.opportunity_id.is_(None))
            .group_by(Opportunity.source_id)
        ).all()
    )

    run_rows = db.execute(
        select(
            ScrapeRun.source_id,
            ScrapeRun.status,
            ScrapeRun.items_found,
            ScrapeRun.items_inserted,
            ScrapeRun.items_updated,
            ScrapeRun.items_failed,
            ScrapeRun.log_summary,
            ScrapeRun.finished_at,
            ScrapeRun.started_at,
        )
        .order_by(ScrapeRun.source_id.asc(), ScrapeRun.finished_at.desc().nullslast(), ScrapeRun.started_at.desc())
    ).all()

    latest_scrape_by_source: dict[int, SourceRunSummary] = {}
    latest_fetch_by_source: dict[int, SourceRunSummary] = {}

    for row in run_rows:
        summary_data: dict = {}
        if row.log_summary:
            try:
                summary_data = json.loads(row.log_summary)
            except json.JSONDecodeError:
                summary_data = {}

        action = summary_data.get("action")
        if action not in {"ingest_feed", "fetch_details"}:
            continue

        summary = SourceRunSummary(
            status=row.status,
            run_at=row.finished_at or row.started_at,
            requested_value=summary_data.get("requested_value"),
            requested_unit=summary_data.get("requested_unit"),
            items_found=row.items_found,
            items_inserted=row.items_inserted,
            items_updated=row.items_updated,
            items_failed=row.items_failed,
            error=summary_data.get("error"),
            extra=summary_data,
        )

        if action == "ingest_feed" and row.source_id not in latest_scrape_by_source:
            latest_scrape_by_source[row.source_id] = summary
        if action == "fetch_details" and row.source_id not in latest_fetch_by_source:
            latest_fetch_by_source[row.source_id] = summary

    return [
        SourceListRow(
            id=row.id,
            name=row.name,
            base_url=row.base_url,
            is_active=row.is_active,
            opportunity_count=row.opportunity_count,
            analyzed_count=row.analyzed_count,
            status_counts=status_counts_by_source.get(row.id, []),
            last_scrape_run=latest_scrape_by_source.get(row.id),
            last_fetch_run=latest_fetch_by_source.get(row.id),
            pending_details=pending_details_by_source.get(row.id, 0),
            pending_analysis=pending_analysis_by_source.get(row.id, 0),
        )
        for row in rows
    ]


def list_filter_options(db: Session) -> dict[str, list[str]]:
    sources = list(db.scalars(select(Source.name).order_by(Source.name.asc())).all())
    statuses = list(
        db.scalars(
            select(Opportunity.status).distinct().where(Opportunity.status.is_not(None)).order_by(Opportunity.status.asc())
        ).all()
    )
    return {"sources": sources, "statuses": statuses}


def list_opportunities_page(
    db: Session,
    *,
    page: int,
    source_name: str | None = None,
    status: str | None = None,
    fit_result: str | None = None,
    fit_level: str | None = None,
    created_from: date | None = None,
    created_to: date | None = None,
    closing_after: date | None = None,
    open_only: bool = False,
) -> OpportunityPage:
    latest_analysis_sq, latest_analysis = _latest_analysis_join()
    base_stmt = (
        select(Opportunity, Source, latest_analysis)
        .join(Source, Opportunity.source_id == Source.id)
        .outerjoin(latest_analysis_sq, latest_analysis_sq.c.opportunity_id == Opportunity.id)
        .outerjoin(latest_analysis, latest_analysis.id == latest_analysis_sq.c.latest_analysis_id)
    )

    if source_name:
        base_stmt = base_stmt.where(Source.name == source_name)
    if status:
        base_stmt = base_stmt.where(Opportunity.status == status)
    if created_from:
        base_stmt = base_stmt.where(Opportunity.created_at >= datetime.combine(created_from, datetime.min.time()))
    if created_to:
        base_stmt = base_stmt.where(Opportunity.created_at < datetime.combine(created_to + timedelta(days=1), datetime.min.time()))
    if closing_after:
        base_stmt = base_stmt.where(Opportunity.closing_date >= closing_after)
    if open_only:
        base_stmt = base_stmt.where(still_open_condition())

    if fit_result == "fit":
        base_stmt = base_stmt.where(latest_analysis.is_fit.is_(True))
        if fit_level == "3":
            base_stmt = base_stmt.where(latest_analysis.fit_score == 3)
        elif fit_level == "2":
            base_stmt = base_stmt.where(latest_analysis.fit_score == 2)
        elif fit_level == "1":
            base_stmt = base_stmt.where(latest_analysis.fit_score == 1)
    elif fit_result == "not_fit":
        base_stmt = base_stmt.where(latest_analysis.is_fit.is_(False))
    elif fit_result == "unanalyzed":
        base_stmt = base_stmt.where(latest_analysis.id.is_(None))

    count_stmt = select(func.count()).select_from(base_stmt.subquery())
    total_items = db.scalar(count_stmt) or 0
    total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
    current_page = min(max(page, 1), total_pages)
    offset = (current_page - 1) * PAGE_SIZE

    rows = db.execute(
        base_stmt
        .order_by(
            # Open opportunities first (closing soonest first), then undated, then closed
            # ones (most recently closed first).
            case(
                (Opportunity.closing_date >= date.today(), 0),
                (Opportunity.closing_date.is_(None), 1),
                else_=2,
            ),
            case((Opportunity.closing_date >= date.today(), Opportunity.closing_date), else_=None).asc(),
            Opportunity.closing_date.desc().nullslast(),
            Opportunity.id.desc(),
        )
        .offset(offset)
        .limit(PAGE_SIZE)
    ).all()

    items = [
        OpportunityListRow(opportunity=opportunity, source=source, latest_analysis=analysis)
        for opportunity, source, analysis in rows
    ]

    return OpportunityPage(
        items=items,
        page=current_page,
        page_size=PAGE_SIZE,
        total_items=total_items,
        total_pages=total_pages,
    )


def get_opportunity_detail(db: Session, opportunity_id: int) -> Opportunity | None:
    return db.scalar(
        select(Opportunity)
        .options(selectinload(Opportunity.source), selectinload(Opportunity.analyses))
        .where(Opportunity.id == opportunity_id)
    )

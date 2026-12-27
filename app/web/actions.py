from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.services.analysis_service import AnalysisRunResult, analyze_opportunities
from app.services.scrape_service import (
    fetch_afn_details,
    fetch_bidsandtenders_details,
    fetch_canadabuys_details,
    fetch_chiefs_of_ontario_details,
    fetch_merx_details,
    fetch_nationtalk_details,
    fetch_ontario_tenders_details,
    ingest_afn_feed,
    ingest_bidsandtenders_feed,
    ingest_canadabuys_feed,
    ingest_chiefs_of_ontario_feed,
    ingest_merx_feed,
    ingest_nationtalk_feed,
    ingest_ontario_tenders_feed,
)
from app.web.labels import source_label

ActionRunner = Callable[[Session, int], Any]


@dataclass(frozen=True)
class ActionFieldConfig:
    name: str = "limit"
    label: str = "Items"
    default: int = 10
    min_value: int = 1
    max_value: int = 200


@dataclass(frozen=True)
class SourceActionSet:
    ingest_feed: ActionRunner
    fetch_details: ActionRunner
    analyze: ActionRunner
    ingest_field: ActionFieldConfig = ActionFieldConfig(default=25)
    fetch_field: ActionFieldConfig = ActionFieldConfig(default=10)
    analyze_field: ActionFieldConfig = ActionFieldConfig(default=10, max_value=2000)


def _run_analysis_for_source(source_name: str) -> ActionRunner:
    def _runner(db: Session, limit: int) -> AnalysisRunResult:
        return analyze_opportunities(db, limit=limit, source_name=source_name)

    return _runner


SOURCE_ACTIONS: dict[str, SourceActionSet] = {
    "canadabuys": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_canadabuys_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_canadabuys_details(db, limit=limit),
        analyze=_run_analysis_for_source("canadabuys"),
    ),
    "merx": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_merx_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_merx_details(db, limit=limit),
        analyze=_run_analysis_for_source("merx"),
    ),
    "bidsandtenders": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_bidsandtenders_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_bidsandtenders_details(db, limit=limit),
        analyze=_run_analysis_for_source("bidsandtenders"),
    ),
    "ontario_tenders": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_ontario_tenders_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_ontario_tenders_details(db, limit=limit),
        analyze=_run_analysis_for_source("ontario_tenders"),
    ),
    "nationtalk": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_nationtalk_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_nationtalk_details(db, limit=limit),
        analyze=_run_analysis_for_source("nationtalk"),
    ),
    "chiefs_of_ontario": SourceActionSet(
        ingest_feed=lambda db, pages: ingest_chiefs_of_ontario_feed(db, limit=50, pages=pages),
        fetch_details=lambda db, limit: fetch_chiefs_of_ontario_details(db, limit=limit),
        analyze=_run_analysis_for_source("chiefs_of_ontario"),
        ingest_field=ActionFieldConfig(
            name="pages",
            label="Pages",
            default=5,
            min_value=1,
            max_value=50,
        ),
    ),
    "afn": SourceActionSet(
        ingest_feed=lambda db, limit: ingest_afn_feed(db, limit=limit),
        fetch_details=lambda db, limit: fetch_afn_details(db, limit=limit),
        analyze=_run_analysis_for_source("afn"),
    ),
}


def get_source_action_config(source_name: str) -> SourceActionSet | None:
    return SOURCE_ACTIONS.get(source_name)


def run_source_action(
    db: Session,
    source_name: str,
    action: str,
    value: int,
) -> tuple[str, str]:
    action_set = SOURCE_ACTIONS.get(source_name)
    if action_set is None:
        raise ValueError(f"Unsupported source: {source_name}")

    action_map = {
        "ingest_feed": action_set.ingest_feed,
        "fetch_details": action_set.fetch_details,
        "analyze": action_set.analyze,
        "recheck": lambda db, limit: analyze_opportunities(db, limit=limit, source_name=source_name, recheck=True),
    }
    runner = action_map.get(action)
    if runner is None:
        raise ValueError(f"Unsupported action: {action}")

    result = runner(db, value)
    level = "error" if mostly_failed(action, result) else "success"
    return summarize_action_result(source_name, action, result, value=value), level


def mostly_failed(action: str, result: Any) -> bool:
    """True when at least half of the postings in a run could not be processed."""
    if action in ("analyze", "recheck") and isinstance(result, AnalysisRunResult):
        return bool(result.stopped_reason) or (result.errors > 0 and result.errors >= result.created)
    if action == "fetch_details":
        updated = sum(1 for _, status in result if status == "updated")
        return len(result) > 0 and len(result) - updated >= updated
    return False


def summarize_action_result(source_name: str, action: str, result: Any, *, value: int) -> str:
    label = source_label(source_name)

    if action == "ingest_feed":
        created = sum(1 for _, was_created in result if was_created)
        existing = len(result) - created
        scope = f"scanned {value} pages and " if source_name == "chiefs_of_ontario" else ""
        if not result:
            return f"{label}: {scope}found no opportunities in the listing."
        next_step = " Next: “Read details”." if created else ""
        return (
            f"{label}: {scope}found {len(result)} opportunities — {created} new, "
            f"{existing} already known.{next_step}"
        )

    if action == "fetch_details":
        updated = sum(1 for _, status in result if status == "updated")
        blocked = sum(1 for _, status in result if status == "blocked")
        errors = sum(1 for _, status in result if status == "error")
        if not result:
            return f"{label}: no postings were waiting to be read."
        parts = [f"read {updated} of {len(result)} postings"]
        if blocked:
            parts.append(f"{blocked} blocked by the site")
        if errors:
            parts.append(f"{errors} failed (they will be retried)")
        next_step = " Next: “Analyze fit”." if updated else ""
        return f"{label}: " + ", ".join(parts) + "." + next_step

    if action in ("analyze", "recheck") and isinstance(result, AnalysisRunResult):
        if not result.processed:
            return f"{label}: no postings were waiting for analysis."
        message = f"{label}: analyzed {result.created} of {result.processed} postings."
        if result.errors:
            message += f" {result.errors} failed."
        if result.stopped_reason:
            message += f" {result.stopped_reason}"
        return message

    return f"{label}: done."

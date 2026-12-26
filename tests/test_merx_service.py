import json
from datetime import date, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base
from app.models import Opportunity, ScrapeRun, Source
from app.services.scrape_service import fetch_merx_details
from app.sources.merx import MerxConnector
from app.utils.time import utcnow


def _build_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


def test_fetch_merx_details_backfills_missing_title_and_organization(monkeypatch) -> None:
    db = _build_session()
    source = Source(name="merx", base_url="https://www.merx.com")
    db.add(source)
    db.commit()
    db.refresh(source)

    existing = Opportunity(
        source_id=source.id,
        url="https://www.merx.com/public/supplier/interception/view-notice/443979315295?origin=0",
        title=None,
        organization=None,
        status="discovered",
    )
    db.add(existing)
    db.commit()

    monkeypatch.setattr(
        "app.services.scrape_service.MerxConnector.fetch_notice_html",
        lambda self, url: "<html></html>",
    )
    monkeypatch.setattr(
        "app.services.scrape_service.parse_merx_notice",
        lambda html: {
            "title": "NRFP 7996 - ASL Interpretation Services",
            "organization": "Insurance Corporation of BC",
            "location": "British Columbia",
            "publication_date": date(2026, 4, 21),
            "closing_date": date(2026, 5, 18),
            "solicitation_number": "NRFP 7996",
            "reference_number": "00005007872",
            "notice_type": "NRFP - Negotiated Request for Proposal (Formal)",
            "purchase_type": "Not Stated",
            "description_raw": "ICBC is looking for a qualified service provider.",
            "raw_text": "Title: NRFP 7996 - ASL Interpretation Services",
        },
    )

    results = fetch_merx_details(db, limit=1)
    refreshed = db.get(Opportunity, existing.id)

    assert results == [(existing.id, "updated")]
    assert refreshed is not None
    assert refreshed.title == "NRFP 7996 - ASL Interpretation Services"
    assert refreshed.organization == "Insurance Corporation of BC"
    assert refreshed.closing_date == date(2026, 5, 18)


def _add_notices(db: Session, ages_in_days: list[int], status: str = "discovered") -> list[int]:
    source = Source(name="merx", base_url="https://www.merx.com")
    db.add(source)
    db.commit()
    ids = []
    for index, age in enumerate(ages_in_days):
        opp = Opportunity(
            source_id=source.id,
            url=f"https://www.merx.com/{index}",
            title=f"Notice {index}",
            status=status,
            created_at=utcnow() - timedelta(days=age),
            updated_at=utcnow() - timedelta(days=age),
        )
        db.add(opp)
        db.commit()
        ids.append(opp.id)
    return ids


def _fake_fetch(monkeypatch, refused: set[int]) -> list[str]:
    """Answer notices in order, refusing the calls whose position is in ``refused``."""
    calls: list[str] = []

    def fetch(self, url):
        calls.append(url)
        if len(calls) in refused:
            raise MerxConnector.RateLimited(url=url, status_code=403)
        return "<html></html>"

    monkeypatch.setattr("app.services.scrape_service.MerxConnector.fetch_notice_html", fetch)
    monkeypatch.setattr("app.services.scrape_service.write_text_file", lambda path, text: None)
    return calls


def test_fetch_merx_details_stops_when_the_site_keeps_refusing(monkeypatch) -> None:
    db = _build_session()
    ids = _add_notices(db, [5, 4, 3, 2, 1])
    calls = _fake_fetch(monkeypatch, refused={2, 3, 4, 5})

    results = fetch_merx_details(db, limit=10, rate_limit_wait_seconds=0)

    # Newest first; two refusals in a row end the run.
    assert len(calls) == 3
    assert results == [(ids[4], "updated"), (ids[3], "error"), (ids[2], "error")]
    assert db.get(Opportunity, ids[0]).status == "discovered"
    summary = json.loads(db.query(ScrapeRun).one().log_summary)
    assert summary["stopped_early"] is True
    assert summary["not_reached"] == 2


def test_fetch_merx_details_continues_after_a_single_refusal(monkeypatch) -> None:
    db = _build_session()
    _add_notices(db, [3, 2, 1])
    calls = _fake_fetch(monkeypatch, refused={1})

    results = fetch_merx_details(db, limit=10, rate_limit_wait_seconds=0)

    assert len(calls) == 3
    assert [status for _, status in results] == ["error", "updated", "updated"]


def test_fetch_merx_details_retries_recent_failures_and_skips_old_ones(monkeypatch) -> None:
    db = _build_session()
    ids = _add_notices(db, [200, 10], status="detail_error")
    _fake_fetch(monkeypatch, refused=set())

    results = fetch_merx_details(db, limit=10)

    assert results == [(ids[1], "updated")]
    assert db.get(Opportunity, ids[0]).status == "detail_error"

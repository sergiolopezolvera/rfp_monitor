from datetime import date, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base
from app.models import LLMAnalysis, Opportunity, Source
from app.schemas import FeedOpportunity
from app.services.scrape_service import (
    fetch_bidsandtenders_details,
    ingest_bidsandtenders_feed,
    repair_bidsandtenders_titles,
)


def _build_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


def test_ingest_bidsandtenders_feed_refreshes_existing_rows_from_feed(monkeypatch) -> None:
    db = _build_session()
    source = Source(name="bidsandtenders", base_url="https://bidsandtenders.ic9.esolg.ca")
    db.add(source)
    db.commit()
    db.refresh(source)

    existing = Opportunity(
        source_id=source.id,
        url="https://bidsandtenders.ic9.esolg.ca/Module/Tenders/en/Tender/Detail/12345",
        title="Old noisy detail title",
        organization=None,
        publication_date=None,
        closing_date=date(2026, 4, 30),
        source_record_id=None,
        description_raw=None,
        status="discovered",
    )
    db.add(existing)
    db.commit()

    feed_item = FeedOpportunity(
        title="Strategic Planning Services",
        url="https://bidsandtenders.ic9.esolg.ca/Module/Tenders/en/Tender/Detail/12345",
        summary="Organization: City of Example | Bid status: Open | Reference number: RFP-2026-01",
        description=None,
        date_published=datetime(2026, 4, 19, 9, 0),
        closing_date=datetime(2026, 5, 1, 14, 0),
        source_record_id="12345",
        organization="City of Example",
        bid_status="Open",
        reference_number="RFP-2026-01",
    )

    monkeypatch.setattr(
        "app.services.scrape_service.BidsAndTendersConnector.fetch_feed_items",
        lambda self, limit=50: [feed_item],
    )

    results = ingest_bidsandtenders_feed(db, limit=1)
    refreshed = db.get(Opportunity, existing.id)

    assert results == [(existing.url, False)]
    assert refreshed is not None
    assert refreshed.title == "Strategic Planning Services"
    assert refreshed.organization == "City of Example"
    assert refreshed.publication_date == date(2026, 4, 19)
    assert refreshed.closing_date == date(2026, 5, 1)
    assert refreshed.source_record_id == "12345"
    assert refreshed.description_raw == feed_item.summary


def test_ingest_moves_portal_record_to_buyer_url_instead_of_duplicating(monkeypatch) -> None:
    db = _build_session()
    source = Source(name="bidsandtenders", base_url="https://bids.bidsandtenders.ca")
    db.add(source)
    db.commit()

    guid = "fefe84e7-2e23-413f-8899-d71df7fd8efd"
    existing = Opportunity(
        source_id=source.id,
        url=f"https://bids.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/{guid}",
        title="Alpha Court – Courtyard Housing",
        source_record_id=guid,
        status="discovered",
    )
    db.add(existing)
    db.commit()

    buyer_url = f"https://serino.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/{guid}"
    feed_item = FeedOpportunity(
        title="Alpha Court – Courtyard Housing",
        url=buyer_url,
        source_record_id=guid,
        organization="Serino Architects",
        closing_date=datetime(2027, 1, 14, 14, 0),
    )
    monkeypatch.setattr(
        "app.services.scrape_service.BidsAndTendersConnector.fetch_feed_items",
        lambda self, limit=50: [feed_item],
    )

    results = ingest_bidsandtenders_feed(db, limit=5)

    assert results == [(buyer_url, False)]
    assert db.query(Opportunity).count() == 1
    refreshed = db.get(Opportunity, existing.id)
    assert refreshed.url == buyer_url
    assert refreshed.organization == "Serino Architects"


def test_update_clips_values_to_column_length() -> None:
    from app.repositories.opportunities import update_opportunity

    db = _build_session()
    source = Source(name="bidsandtenders")
    db.add(source)
    db.commit()
    opp = Opportunity(source_id=source.id, url="https://x/1", status="discovered")
    db.add(opp)
    db.commit()

    update_opportunity(db, opp, organization="O" * 600, notice_type="T" * 300)

    assert len(opp.organization) == 255
    assert len(opp.notice_type) == 100


def test_detail_fetch_keeps_going_after_one_bad_posting(monkeypatch) -> None:
    from app.services import scrape_service

    db = _build_session()
    source = Source(name="bidsandtenders")
    db.add(source)
    db.commit()
    bad = Opportunity(source_id=source.id, url="https://x/bad", status="discovered")
    good = Opportunity(source_id=source.id, url="https://x/good", status="discovered")
    db.add_all([bad, good])
    db.commit()

    monkeypatch.setattr(
        "app.services.scrape_service.BidsAndTendersConnector.fetch_notice_html",
        lambda self, url: url,
    )

    def fake_parse(html: str) -> dict:
        if html.endswith("bad"):
            raise ValueError("broken page")
        return {"raw_text": "text", "title": "Good one", "description_raw": "Scope"}

    monkeypatch.setattr(scrape_service, "parse_bidsandtenders_notice", fake_parse)
    monkeypatch.setattr(scrape_service, "write_text_file", lambda path, text: None)

    results = scrape_service.fetch_bidsandtenders_details(db, limit=10)

    assert sorted(status for _, status in results) == ["error", "updated"]
    assert db.get(Opportunity, bad.id).status == "detail_error"
    assert db.get(Opportunity, good.id).status == "detail_fetched"


def test_bids_titled_view_are_read_and_analyzed_again(monkeypatch) -> None:
    db = _build_session()
    source = Source(name="bidsandtenders", base_url="https://bids.bidsandtenders.ca")
    other = Source(name="merx", base_url="https://www.merx.com")
    db.add_all([source, other])
    db.commit()
    wrong = Opportunity(source_id=source.id, url="https://x/1", title="View", organization="City of Burnaby", status="detail_fetched")
    right = Opportunity(source_id=source.id, url="https://x/2", title="Viewpoint Park Study", status="detail_fetched")
    elsewhere = Opportunity(source_id=other.id, url="https://x/3", title="View", status="detail_fetched")
    db.add_all([wrong, right, elsewhere])
    db.commit()
    db.add_all([LLMAnalysis(opportunity_id=o.id, is_fit=False) for o in (wrong, right, elsewhere)])
    db.commit()

    assert repair_bidsandtenders_titles(db) == 1
    assert repair_bidsandtenders_titles(db) == 0
    assert (wrong.title, wrong.status, wrong.organization) == (None, "discovered", "City of Burnaby")
    assert {a.opportunity_id for a in db.query(LLMAnalysis)} == {right.id, elsewhere.id}

    monkeypatch.setattr("app.services.scrape_service.write_text_file", lambda path, text: None)
    monkeypatch.setattr(
        "app.services.scrape_service.BidsAndTendersConnector.fetch_notice_html",
        lambda self, url: """<h1>247-12-26 - Refuse Truck</h1><h2>View Details</h2><table>
            <tr><th>Bid Number:</th><td>247-12-26</td></tr>
            <tr><th>Bid Name:</th><td>Supply and Delivery of One Refuse Truck</td></tr>
            <tr><th>Bid Status:</th><td>Open</td></tr></table>""",
    )
    fetch_bidsandtenders_details(db, limit=10)
    db.refresh(wrong)
    assert (wrong.title, wrong.status) == ("Supply and Delivery of One Refuse Truck", "detail_fetched")

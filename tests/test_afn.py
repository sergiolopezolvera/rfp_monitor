import json
from datetime import date, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Base, Opportunity
from app.parsers.afn_parser import extract_closing_date, parse_afn_notice
from app.services import scrape_service
from app.services.source_service import seed_default_sources
from app.sources.afn import AFNConnector
from app.utils.time import utcnow

TYPES = [
    {"id": 1688, "name": "Career", "slug": "career"},
    {"id": 1713, "name": "Demande de propositions", "slug": "demande-de-propositions"},
    {"id": 1722, "name": "Request for Interest", "slug": "request-for-interest"},
    {"id": 1689, "name": "RFP", "slug": "rfp"},
]


def _row(row_id: int, title: str, type_id: int, lang: str = "en") -> dict:
    prefix = "fr/" if lang == "fr" else ""
    return {
        "id": row_id,
        "date": (utcnow() - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S"),
        "link": f"https://afn.ca/{prefix}opportunities/posting-{row_id}/",
        "title": {"rendered": title},
        "opportunity_types": [type_id],
        "lang": lang,
    }


ROWS = [
    _row(1, "Plan de souveraineté", 1713, "fr"),
    _row(2, "Research &#038; Engagement Plan", 1689),
    _row(3, "Policy Analyst", 1688),
    _row(4, "Expert Panel", 1722),
]
# Markup as published: the date sits in its own span.
CONTENT = (
    '<h2 class="h4">Objective</h2><p>Work will be conducted between January 4, 2027, and March 31, 2028</p>'
    "<p>Questions must be received no later than December 1, 2026.</p>"
    "<p><span>All proposals shall be received by the AFN no later than </span><b><span>December 11, 2026</span></b>"
    '<span>.&nbsp;</span></p><p><a href="https://afn.ca/x.pdf">Annex</a></p>'
)


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/opportunity_types"):
        return httpx.Response(200, json=TYPES)
    if path.endswith("/opportunity"):
        assert request.url.params["after"]
        return httpx.Response(200, json=ROWS)
    row_id = int(path.rsplit("/", 1)[1])
    row = next(row for row in ROWS if row["id"] == row_id)
    return httpx.Response(200, json={**row, "content": {"rendered": CONTENT}})


def _connector() -> AFNConnector:
    return AFNConnector(client=httpx.Client(transport=httpx.MockTransport(_handler)))


def test_feed_keeps_english_requests_only() -> None:
    items = _connector().fetch_feed_items()

    assert [(item.title, item.notice_type) for item in items] == [
        ("Research & Engagement Plan", "Request for Proposals"),
        ("Expert Panel", "Request for Interest"),
    ]
    assert len(_connector().fetch_feed_items(limit=1)) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("received by the AFN no later than May 23, 2025, by 5:00pm EDT.", date(2025, 5, 23)),
        ("shall be received no later than 5:00pm EDT on Friday, June 5, 2026.", date(2026, 6, 5)),
        ("The deadline for submitting a proposal is Friday, October 23 2026", date(2026, 10, 23)),
        ("must be received by the AFN (5:00 pm EST) September 4, 2026", date(2026, 9, 4)),
        ("must be received by the close of business (5:00pm EST) on December 11, 2026.", date(2026, 12, 11)),
        ("Submit questions no later than May 1, 2026. Proposals are due by Sept. 9, 2026.", date(2026, 9, 9)),
        ("Work will be conducted between January 4, 2027, and March 31, 2028", None),
        ("no later than February 31, 2026", None),
        ("should be received no later than 12:00 (noon) EDT on October 16, 2026", date(2026, 10, 16)),
        (
            "Deadline for Questions Sep 11, 2026\n"
            "Requests for clarification and/or questions must be received by 5:00 pm ET on September 11, 2026\n"
            "Responses to this RFP must be received September 16, 2026, by 5:00 pm ET.\n"
            "Deadline for proposal submission Sep 16, 2026",
            date(2026, 9, 16),
        ),
    ],
)
def test_closing_date_phrases(text: str, expected: date | None) -> None:
    assert extract_closing_date(text) == expected


def test_parse_notice() -> None:
    parsed = parse_afn_notice(json.dumps({**ROWS[1], "content": {"rendered": CONTENT}}))

    assert parsed["title"] == "Research & Engagement Plan"
    assert parsed["closing_date"] == date(2026, 12, 11)
    assert "no later than December 11, 2026." in parsed["description_raw"]
    assert "- Annex: https://afn.ca/x.pdf" in parsed["raw_text"]


def test_ingest_and_details(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(scrape_service, "AFNConnector", _connector)
    monkeypatch.setattr(scrape_service, "build_raw_html_path", lambda source, record: tmp_path / f"{record}.html")
    monkeypatch.setattr(scrape_service, "build_raw_text_path", lambda source, record: tmp_path / f"{record}.txt")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        seed_default_sources(db)
        assert [created for _, created in scrape_service.ingest_afn_feed(db)] == [True, True]
        assert [created for _, created in scrape_service.ingest_afn_feed(db)] == [False, False]
        assert [status for _, status in scrape_service.fetch_afn_details(db)] == ["updated", "updated"]

        rows = db.scalars(select(Opportunity).order_by(Opportunity.id)).all()
        assert [row.notice_type for row in rows] == ["Request for Proposals", "Request for Interest"]
        assert {row.status for row in rows} == {"detail_fetched"}
        assert rows[0].closing_date == date(2026, 12, 11)

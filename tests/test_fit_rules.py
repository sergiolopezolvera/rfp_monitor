import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import Job, LLMAnalysis, Opportunity, Source
from app.parsers.chiefsofontario_parser import extract_closing_date_from_text
from app.services import analysis_service
from app.services.scrape_service import fill_chiefs_of_ontario_closing_dates
from app.utils.time import utcnow
from app.web.dependencies import get_db
from app.web.main import app
from app.web.queries import count_postings_to_recheck

TODAY = date.today()
COO_TEXT = (
    "The final report is intended to be delivered to First Nations Leadership by June 4, 2027. "
    "Packages to be clearly marked: “Research and Analysis” by January 1, 2027, 12:00 p.m. Eastern Time (ET). "
    "Selection of consultant will be awarded by January 15, 2027."
)


@pytest.fixture()
def sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    with factory() as db:
        db.add_all([Source(id=1, name="merx", base_url="https://x"), Source(id=2, name="chiefs_of_ontario", base_url="https://y")])
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture()
def client(sessions):
    def _get_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = _get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def _add(db, id, *, closes=5, version="system_prompt_v1", fit=True, **fields):
    closing = None if closes is None else TODAY + timedelta(days=closes)
    values = {"source_id": 1, "title": f"Posting {id}", "status": "detail_fetched", "closing_date": closing, **fields}
    db.add(Opportunity(id=id, url=f"https://x/{id}", **values))
    if version:
        db.add(LLMAnalysis(opportunity_id=id, model="m", prompt_version=version, is_fit=fit, fit_score=3 if fit else None))


@pytest.fixture()
def fake_openai(monkeypatch):
    seen = []

    def create(**kwargs):
        seen.append(kwargs["messages"][1]["content"].split("\n")[0])
        content = json.dumps({"isFit": False, "fitScore": None, "reasoning": "Mismatch under Guideline #0A"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None)

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(analysis_service, "OpenAI", lambda **_: fake)
    return seen


def test_recheck_takes_only_open_postings_judged_by_older_rules(sessions, fake_openai) -> None:
    with sessions() as db:
        _add(db, 1, fit=False)
        _add(db, 2)
        _add(db, 3, closes=-1)
        _add(db, 4, version=analysis_service.PROMPT_VERSION)
        _add(db, 5, version=None)
        db.commit()
        assert count_postings_to_recheck(db) == {1: 2}

        result = analysis_service.analyze_opportunities(db, limit=100, source_name="merx", recheck=True)

        assert result.created == 2
        assert fake_openai == ["Title:Posting 2", "Title:Posting 1"]  # current fits first
        assert count_postings_to_recheck(db) == {}


def test_recheck_replaces_the_result_shown_and_keeps_the_old_one(client, sessions, fake_openai) -> None:
    with sessions() as db:
        _add(db, 1)
        db.commit()
    assert "Posting 1" in client.get("/opportunities?fit=good&open_only=1").text

    with sessions() as db:
        analysis_service.analyze_opportunities(db, limit=100, recheck=True)
        assert db.query(LLMAnalysis).count() == 2
    assert "Posting 1" not in client.get("/opportunities?fit=good&open_only=1").text


def test_recheck_button_queues_a_job_per_source(client, sessions) -> None:
    assert "Re-check open postings" not in client.get("/sources").text
    with sessions() as db:
        _add(db, 1)
        _add(db, 2, source_id=2)
        db.commit()
    assert "Re-check open postings (2)" in client.get("/sources").text

    client.post("/jobs/recheck-open")

    with sessions() as db:
        assert [(j.source_id, j.action) for j in db.query(Job).order_by(Job.source_id)] == [(1, "recheck"), (2, "recheck")]
    assert "Re-check fit" in client.get("/sources").text


def test_open_only_includes_recent_postings_without_closing_date(client, sessions) -> None:
    with sessions() as db:
        _add(db, 1, closes=None, publication_date=TODAY - timedelta(days=10))
        _add(db, 2, closes=None, publication_date=TODAY - timedelta(days=300))
        _add(db, 3, closes=None, created_at=utcnow() - timedelta(days=300))
        _add(db, 4, closes=-2)
        db.commit()
    html = client.get("/opportunities?fit=good&open_only=1").text
    assert "Posting 1" in html
    assert not any(f"Posting {n}" in html for n in (2, 3, 4))
    assert client.get("/opportunities/export?fit=good&open_only=1").status_code == 200


def test_chiefs_of_ontario_deadline_with_time_is_found() -> None:
    assert extract_closing_date_from_text(COO_TEXT) == date(2027, 1, 1)
    assert extract_closing_date_from_text("Questions will be accepted by May 3, 2027, 4:00 p.m. ET.") is None


def test_missing_chiefs_of_ontario_dates_are_filled_in(sessions) -> None:
    with sessions() as db:
        _add(db, 1, source_id=2, closes=None, description_raw=COO_TEXT)
        _add(db, 2, source_id=2, closes=None, description_raw="No dates here.")
        db.commit()
        assert fill_chiefs_of_ontario_closing_dates(db) == 1
        assert db.get(Opportunity, 1).closing_date == date(2027, 1, 1)
        assert fill_chiefs_of_ontario_closing_dates(db) == 0


def test_prompt_puts_the_construction_rule_first() -> None:
    message = analysis_service._build_system_message()
    assert message.index("0. Identify the Main Deliverable") < message.index("1. Check for Direct Core Service Match")


def test_recheck_button_for_a_single_source(client, sessions) -> None:
    with sessions() as db:
        _add(db, 1)
        _add(db, 2, source_id=2)
        db.commit()
    assert "Re-check open postings from MERX (1)" in client.get("/sources").text

    client.post("/sources/merx/actions/recheck", data={"limit": 1})

    with sessions() as db:
        assert [(j.source_id, j.action, j.requested_value) for j in db.query(Job)] == [(1, "recheck", 1)]


def test_only_physical_works_mismatches_of_the_previous_rules_are_rechecked(sessions) -> None:
    with sessions() as db:
        _add(db, 1, version=analysis_service.PREVIOUS_VERSION, fit=False, title="Green Infrastructure Strategy")
        _add(db, 2, version=analysis_service.PREVIOUS_VERSION, fit=False, title="Software Strategy")
        _add(db, 3, version=analysis_service.PREVIOUS_VERSION, title="Housing Study")
        _add(db, 4, version=analysis_service.PREVIOUS_VERSION, fit=False, title="Snow removal")
        db.flush()
        db.query(LLMAnalysis).filter_by(opportunity_id=4).one().reasoning = "Mismatch under Guideline #0A: works"
        db.query(LLMAnalysis).filter_by(opportunity_id=1).one().reasoning = "Mismatch under Guideline #0A: works"
        db.query(LLMAnalysis).filter_by(opportunity_id=2).one().reasoning = "Mismatch under Guideline #3"
        db.commit()
        assert [o.id for o in db.scalars(analysis_service.outdated_open_postings())] == [1]

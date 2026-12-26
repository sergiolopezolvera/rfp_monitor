import threading
from datetime import timedelta
from time import monotonic, sleep

import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import Job, LLMAnalysis, Opportunity, Source
from app.services import analysis_service, job_service
from app.services.progress import track
from app.utils.time import utcnow
from app.web.dependencies import get_db
from app.web.main import app
from app.worker import WorkerPool


@pytest.fixture()
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}", connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, future=True)
    with factory() as db:
        db.add_all([Source(name=name, base_url="https://x") for name in ("merx", "canadabuys", "nationtalk")])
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


def _enqueue(sessions, source_id=1, action="analyze", value=10) -> int:
    with sessions() as db:
        return job_service.enqueue_job(db, source_id=source_id, action=action, requested_value=value)[0].id


def _job(sessions, job_id) -> Job:
    with sessions() as db:
        return db.get(Job, job_id)


def _claim(sessions, worker_id) -> int | None:
    with sessions() as db:
        return job_service.claim_next_job(db, worker_id)


def _wait_for(condition, timeout=10.0) -> None:
    deadline = monotonic() + timeout
    while not condition():
        assert monotonic() < deadline, "timed out"
        sleep(0.02)


# ------------------------------------------------------------------ queue


def test_same_action_is_queued_once_until_it_finishes(sessions) -> None:
    first = _enqueue(sessions)
    assert _enqueue(sessions) == first
    assert _claim(sessions, "w1") == first
    assert _enqueue(sessions) == first

    with sessions() as db:
        assert job_service.finish_job(db, first, "w1", status="done", message="ok")
    assert _enqueue(sessions) != first


def test_sources_run_in_parallel_but_one_job_each(sessions) -> None:
    find, read = _enqueue(sessions, 1, "ingest_feed"), _enqueue(sessions, 1, "fetch_details")
    other = _enqueue(sessions, 2, "analyze")

    assert _claim(sessions, "w1") == find
    assert _claim(sessions, "w2") == other
    assert _claim(sessions, "w3") is None

    with sessions() as db:
        job_service.finish_job(db, find, "w1", status="done", message="")
    assert _claim(sessions, "w3") == read


def test_many_workers_never_share_a_job_or_a_source(sessions) -> None:
    for source_id in (1, 2, 3):
        for action in ("ingest_feed", "fetch_details", "analyze"):
            _enqueue(sessions, source_id, action)
    claimed: list[int] = []
    barrier = threading.Barrier(8)

    def claim(index: int) -> None:
        barrier.wait()
        job_id = _claim(sessions, f"w{index}")
        if job_id:
            claimed.append(job_id)

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert len(claimed) == len(set(claimed))
    sources = [_job(sessions, job_id).source_id for job_id in claimed]
    assert len(sources) == len(set(sources))


def test_job_of_a_dead_worker_returns_to_the_queue(sessions) -> None:
    job_id = _enqueue(sessions)
    _claim(sessions, "dead")
    with sessions() as db:
        assert job_service.recover_stale_jobs(db) == 0
        db.get(Job, job_id).heartbeat_at = utcnow() - timedelta(minutes=10)
        db.commit()
        assert job_service.recover_stale_jobs(db) == 1

    assert _claim(sessions, "alive") == job_id
    with sessions() as db:
        # The old worker can no longer touch the job.
        assert not job_service.finish_job(db, job_id, "dead", status="done", message="")
        assert job_service.is_stop_requested(db, job_id, "dead")
        assert not job_service.is_stop_requested(db, job_id, "alive")


def test_job_that_keeps_killing_its_worker_is_given_up(sessions) -> None:
    job_id = _enqueue(sessions)
    for _ in range(job_service.MAX_ATTEMPTS):
        assert _claim(sessions, "w") == job_id
        with sessions() as db:
            db.get(Job, job_id).heartbeat_at = utcnow() - timedelta(minutes=10)
            db.commit()
            job_service.recover_stale_jobs(db)

    assert _job(sessions, job_id).status == "failed"
    assert _claim(sessions, "w") is None


# ------------------------------------------------------------------ worker


def test_worker_reports_progress_and_can_be_stopped(sessions, monkeypatch) -> None:
    monkeypatch.setattr("app.worker.MONITOR_INTERVAL_SECONDS", 0.0)
    seen: list[int] = []
    go_on = threading.Event()

    def runner(db, source_name, action, value):
        for item in track(list(range(100))):
            seen.append(item)
            if item == 4:
                go_on.wait(10)
        return f"did {len(seen)}", "success"

    monkeypatch.setattr("app.worker.run_source_action", runner)
    job_id = _enqueue(sessions, value=100)
    pool = WorkerPool(sessions, threads=1)
    thread = threading.Thread(target=pool.run_pending)
    thread.start()
    _wait_for(lambda: len(seen) == 5)
    job = _job(sessions, job_id)
    assert (job.progress_done, job.progress_total) == (4, 100)

    with sessions() as db:
        assert job_service.request_cancel(db, job_id)
    go_on.set()
    thread.join(10)

    job = _job(sessions, job_id)
    assert job.status == "cancelled"
    assert job.progress_done == 5
    assert "did 5" in job.message


def test_shutdown_requeues_the_job_and_it_continues_with_the_rest(sessions, monkeypatch) -> None:
    limits: list[int] = []
    started = threading.Event()

    def runner(db, source_name, action, value):
        limits.append(value)
        for _ in track(list(range(value))):
            started.set()
            sleep(0.05 if len(limits) == 1 else 0)
        return "ok", "success"

    monkeypatch.setattr("app.worker.run_source_action", runner)
    job_id = _enqueue(sessions, value=100)
    first = WorkerPool(sessions, threads=1)
    first.start()
    assert started.wait(10)
    first.stop()

    job = _job(sessions, job_id)
    assert job.status == "queued"
    assert job.attempts == 0
    done = job.progress_done
    assert 0 < done < 100

    WorkerPool(sessions).run_pending()
    assert limits == [100, 100 - done]
    job = _job(sessions, job_id)
    assert (job.status, job.progress_done, job.progress_total) == ("done", 100, 100)


def test_a_crashing_action_fails_only_its_job(sessions, monkeypatch) -> None:
    def runner(db, source_name, action, value):
        if source_name == "merx":
            raise RuntimeError("boom")
        return "ok", "success"

    monkeypatch.setattr("app.worker.run_source_action", runner)
    bad, good = _enqueue(sessions, 1), _enqueue(sessions, 2)

    assert WorkerPool(sessions).run_pending() == 2
    assert _job(sessions, bad).status == "failed"
    assert "boom" in _job(sessions, bad).message
    assert _job(sessions, good).status == "done"


# ------------------------------------------------------------------ analysis


def _openai_error(cls, status: int, message: str):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.openai.com"))
    return cls(message, response=response, body=None)


def _run_analysis(sessions, monkeypatch, error: Exception):
    calls = []

    class FakeOpenAI:
        def __init__(self, **_):
            self.chat = self
            self.completions = self

        def create(self, **_):
            calls.append(1)
            raise error

    monkeypatch.setattr(analysis_service, "OpenAI", FakeOpenAI)
    with sessions() as db:
        db.add_all([Opportunity(source_id=1, url=f"https://x/{i}", status="detail_fetched") for i in range(20)])
        db.commit()
    job_id = _enqueue(sessions, value=None)
    WorkerPool(sessions).run_pending()
    with sessions() as db:
        assert db.query(LLMAnalysis).count() == 0
    return len(calls), _job(sessions, job_id)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_openai_error(openai.RateLimitError, 429, "You have no credits remaining."), "no credits"),
        (_openai_error(openai.AuthenticationError, 401, "bad key"), "API key"),
        (_openai_error(openai.NotFoundError, 404, "model retired"), "OPENAI_MODEL"),
    ],
)
def test_analysis_stops_at_the_first_hopeless_error(sessions, monkeypatch, error, expected) -> None:
    calls, job = _run_analysis(sessions, monkeypatch, error)
    assert calls == 1
    assert job.status == "failed"
    assert expected in job.message


def test_analysis_stops_after_several_failures_in_a_row(sessions, monkeypatch) -> None:
    calls, job = _run_analysis(sessions, monkeypatch, ValueError("odd answer"))
    assert calls == analysis_service.MAX_ERRORS_IN_A_ROW
    assert job.status == "failed"


# ------------------------------------------------------------------ web


def test_buttons_queue_jobs_and_the_page_follows_them(client, sessions) -> None:
    response = client.post("/sources/merx/actions/analyze", data={"limit": 999999}, follow_redirects=False)
    assert response.status_code == 303

    jobs = client.get("/jobs/active").json()["jobs"]
    assert [(j["source"], j["action"], j["status"]) for j in jobs] == [("merx", "analyze", "queued")]
    assert _job(sessions, jobs[0]["id"]).requested_value == 2000  # held to the field's maximum
    html = client.get("/sources").text
    assert "Waiting for its turn" in html

    client.post(f"/jobs/{jobs[0]['id']}/cancel")
    assert client.get("/jobs/active").json() == {"jobs": []}
    assert "Removed from the queue." in client.get("/sources").text


def test_unknown_source_or_action_is_not_queued(client) -> None:
    assert client.post("/sources/nope/actions/analyze").status_code == 404
    assert client.post("/sources/merx/actions/nope").status_code == 404


def test_analyze_all_queues_every_source_with_postings_waiting(client, sessions) -> None:
    with sessions() as db:
        db.add_all([
            Opportunity(source_id=1, url="https://x/1", status="detail_fetched"),
            Opportunity(source_id=2, url="https://x/2", status="detail_fetched"),
            Opportunity(source_id=3, url="https://x/3", status="discovered"),
        ])
        db.commit()

    client.post("/jobs/analyze-all")

    with sessions() as db:
        jobs = db.query(Job).order_by(Job.source_id).all()
        assert [(j.source_id, j.action, j.requested_value) for j in jobs] == [(1, "analyze", None), (2, "analyze", None)]

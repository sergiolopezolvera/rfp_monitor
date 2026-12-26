from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

import app.models  # noqa: F401
from app.config import settings
from app.db import Base, SessionLocal, engine
from app.services.scrape_service import fill_chiefs_of_ontario_closing_dates, repair_bidsandtenders_titles
from app.services.source_service import seed_default_sources
from app.web.routes.dashboard import router as dashboard_router
from app.web.routes.files import router as files_router
from app.web.routes.jobs import router as jobs_router
from app.web.routes.opportunities import router as opportunities_router
from app.web.routes.sources import router as sources_router
from app.worker import WorkerPool


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    pool = None
    if settings.run_worker and not settings.is_pull_request:
        pool = WorkerPool(SessionLocal, threads=settings.worker_threads)
        pool.start()
    yield
    if pool is not None:
        pool.stop()


def create_app() -> FastAPI:
    settings.ensure_directories()
    Base.metadata.create_all(bind=engine)

    with SessionLocal() as db:
        seed_default_sources(db)
        if not settings.is_pull_request:
            repair_bidsandtenders_titles(db)
            fill_chiefs_of_ontario_closing_dates(db)


    app = FastAPI(title="RFP Monitor Dashboard", lifespan=lifespan)
    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(dashboard_router)
    app.include_router(sources_router)
    app.include_router(jobs_router)
    app.include_router(opportunities_router)
    app.include_router(files_router)
    return app


app = create_app()

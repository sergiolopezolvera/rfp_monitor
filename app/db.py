from urllib.parse import urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    """Base class for all ORM models."""


connect_args = {}

if settings.database_url.startswith("sqlite"):
    # Background jobs write from several threads: wait for the lock instead of failing.
    connect_args["timeout"] = 30

if settings.database_url:
    parsed_url = urlparse(settings.database_url)
    if parsed_url.hostname and ("render.com" in parsed_url.hostname or "supabase" in parsed_url.hostname):
        connect_args["sslmode"] = "require"

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    echo=False,
    future=True,
    # Jobs hold connections for long periods; replace the ones the server dropped.
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    future=True,
)

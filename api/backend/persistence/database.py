"""Lazy independent catalog connection setup."""

from __future__ import annotations

import os

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker


def catalog_database_url() -> str:
    url = os.environ.get("METATABLES_CATALOG_DATABASE_URL")
    if not url:
        raise RuntimeError("METATABLES_CATALOG_DATABASE_URL is required")
    return url


def create_catalog_engine(
    url: str | None = None, *, allow_sqlite_for_tests: bool = False
) -> Engine:
    configured_url = url or catalog_database_url()
    driver = make_url(configured_url).get_backend_name()
    if driver != "postgresql" and not (allow_sqlite_for_tests and driver == "sqlite"):
        raise ValueError("Independent catalog runtime requires PostgreSQL")
    return create_engine(configured_url, pool_pre_ping=True, future=True)


def catalog_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)

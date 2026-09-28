"""Serialize catalog mutations that share one Organization Environment."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


def lock_environment(session: Session, environment_uid: UUID) -> None:
    """Take a PostgreSQL transaction-scoped lock before reading mutable state.

    SQLite is only an isolated test backend and has no equivalent advisory
    lock. The production concurrency guarantee requires PostgreSQL tests.
    """
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"metatables:environment:{environment_uid}"},
        )

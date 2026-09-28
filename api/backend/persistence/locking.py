"""Serialize catalog mutations that share one Organization Environment."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


def lock_environment(session: Session, environment_uid: UUID) -> None:
    """Take a PostgreSQL transaction-scoped lock before reading mutable state.

    SQLite serializes catalog transactions with BEGIN IMMEDIATE. This also
    establishes the write lock for externally supplied SQLite test engines.
    """
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"metatables:environment:{environment_uid}"},
        )
    elif session.get_bind().dialect.name == "sqlite":
        connection = session.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")

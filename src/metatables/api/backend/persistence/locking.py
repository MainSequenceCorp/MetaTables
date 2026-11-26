"""Serialize catalog mutations using the selected backend's lock semantics."""
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from metatables.api.backend.backends.registry import engine_descriptor


def lock_catalog(session: Session) -> None:
    engine_descriptor(session.get_bind().dialect.name).catalog.lock(session)


def lock_shared_catalog(session: Session) -> None:
    """The shared guard admission holds, with lock waits bounded by the request deadline."""
    engine_descriptor(session.get_bind().dialect.name).catalog.lock_shared(session)


def lock_row(session: Session, model, key):
    """``model``'s row ``key``, read fresh and locked until the transaction ends; None when missing.

    SQLAlchemy renders ``with_for_update()`` as nothing on SQL Server, so the lock is
    named there (MetaTables #167). SQLite's writer lock already holds every row.
    """
    (column,) = inspect(model).primary_key
    return session.scalars(
        select(model).where(column == key).with_for_update()
        .with_hint(model, "WITH (XLOCK, ROWLOCK)", "mssql")
        .execution_options(populate_existing=True)
    ).one_or_none()

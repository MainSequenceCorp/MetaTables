"""Serialize catalog mutations using the selected backend's lock semantics."""
from sqlalchemy.orm import Session

from metatables.api.backend.backends.registry import engine_descriptor


def lock_catalog(session: Session) -> None:
    engine_descriptor(session.get_bind().dialect.name).catalog.lock(session)

"""Serialize catalog mutations using the selected backend's lock semantics."""
from sqlalchemy.orm import Session

from metatables.api.backend.backends.registry import engine_descriptor


def lock_catalog(session: Session) -> None:
    engine_descriptor(session.get_bind().dialect.name).catalog.lock(session)


def lock_shared_catalog(session: Session) -> None:
    """The shared guard admission holds, with lock waits bounded by the request deadline."""
    engine_descriptor(session.get_bind().dialect.name).catalog.lock_shared(session)

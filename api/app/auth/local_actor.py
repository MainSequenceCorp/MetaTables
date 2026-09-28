"""Catalog session dependency shared by protected routes."""

from __future__ import annotations

from functools import lru_cache
from typing import Iterator

from fastapi import HTTPException
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.orm import Session, sessionmaker

from api.backend.persistence.database import catalog_database_url, create_catalog_engine


@lru_cache(maxsize=1)
def _session_factory(url: str) -> sessionmaker[Session]:
    return sessionmaker(create_catalog_engine(url), expire_on_commit=False)


def catalog_session_factory() -> sessionmaker[Session]:
    try:
        return _session_factory(catalog_database_url())
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc


def catalog_session() -> Iterator[Session]:
    factory = catalog_session_factory()
    with factory() as session:
        try:
            yield session
        except (DisconnectionError, InterfaceError, OperationalError, TimeoutError) as exc:
            raise HTTPException(
                status_code=503, detail="MetaTables catalog is unavailable."
            ) from exc

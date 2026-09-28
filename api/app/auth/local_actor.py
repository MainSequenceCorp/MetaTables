"""Catalog session dependency shared by protected routes."""

from __future__ import annotations

from functools import lru_cache
from typing import Iterator

from fastapi import HTTPException, Request
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.orm import Session, sessionmaker

from api.backend.persistence.database import catalog_database_url, create_catalog_engine


@lru_cache(maxsize=1)
def _session_factory(url: str, local: bool = False) -> sessionmaker[Session]:
    return sessionmaker(create_catalog_engine(url, allow_sqlite=local), expire_on_commit=False)


def catalog_session_factory(request: Request = None) -> sessionmaker[Session]:
    try:
        if request is not None:
            state = request.app.state.runtime
            if state.config.local_mode and state.workspace is not None:
                return _session_factory(state.workspace.catalog_url, True)
        return _session_factory(catalog_database_url())
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc


def catalog_session(request: Request = None) -> Iterator[Session]:
    factory = catalog_session_factory(request)
    with factory() as session:
        try:
            yield session
        except (DisconnectionError, InterfaceError, OperationalError, TimeoutError) as exc:
            raise HTTPException(
                status_code=503, detail="MetaTables catalog is unavailable."
            ) from exc

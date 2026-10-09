"""Catalog session dependency shared by protected routes."""

from __future__ import annotations

from functools import lru_cache
from typing import Iterator

from fastapi import HTTPException, Request
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.backend.persistence.database import create_catalog_engine
from metatables.api.request_timing import thread_started


@lru_cache(maxsize=1)
def _session_factory(url: str, local: bool = False) -> sessionmaker[Session]:
    return sessionmaker(create_catalog_engine(url, allow_sqlite=local), expire_on_commit=False)


def catalog_session_factory(request: Request = None) -> sessionmaker[Session]:
    try:
        if request is not None:
            state = request.app.state.runtime
            if state.bootstrap is not None:
                if not state.bootstrap.active:
                    raise HTTPException(503, "Initialize the runtime DataSource in Settings first.")
                return state.bootstrap.factory
            if state.binding.catalog_url:
                return _session_factory(state.binding.catalog_url, bool(state.binding.workspace))
        raise RuntimeError("No runtime DataSource is active.")
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc


def active_catalog_factory(app) -> sessionmaker[Session] | None:
    """The active runtime's catalog sessions for background work, or None while unavailable."""
    from types import SimpleNamespace
    try:
        return catalog_session_factory(SimpleNamespace(app=app))
    except HTTPException:
        return None


def catalog_session(request: Request = None) -> Iterator[Session]:
    # Some routes open the catalog session before admission (see admit_request).
    thread_started()
    factory = catalog_session_factory(request)
    with factory() as session:
        try:
            from metatables.api.app.runtime import data_source_provider
            from metatables.api.backend.backends.access import install_session_security
            from metatables.api.backend.backends.registry import backend_for
            from metatables.api.backend.integrations.catalog_data_sources import (
                CatalogDataSourceProvider,
            )
            if request is not None and request.app.state.runtime.bootstrap is not None:
                provider = data_source_provider(request.app.state.runtime)
                if isinstance(provider, CatalogDataSourceProvider):
                    bound = CatalogDataSourceProvider(provider.session_factory, provider.credentials,
                        binding=provider.binding, session=session)
                    install_session_security(session, lambda: backend_for(bound.get(bound.default_uid())))
            yield session
            if session.info.pop("physical_write_pending", False):
                session.commit()
        except (DisconnectionError, InterfaceError, OperationalError, TimeoutError) as exc:
            raise HTTPException(
                status_code=503, detail="MetaTables catalog is unavailable."
            ) from exc

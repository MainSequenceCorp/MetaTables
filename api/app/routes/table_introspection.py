"""Protected MetaTable physical introspection through the granted DataSource."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.orm import Session, sessionmaker

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session_factory
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_introspection import (
    PhysicalIntrospectionError,
    introspect_postgresql_table,
)
from api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
)
from api.backend.operations.introspect_table import introspect_table
from api.backend.persistence.models import MetaTable

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def data_source_provider(request: Request) -> DataSourceProvider:
    """Use the already configured local or hosted DataSource boundary."""
    from api.app.runtime import data_source_provider as runtime_data_sources
    try:
        return runtime_data_sources(request.app.state.runtime)
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(status_code=503, detail='DataSource service is unavailable.') from exc
    except DataSourceAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc


def physical_introspector() -> Callable[..., dict[str, Any]]:
    return introspect_postgresql_table


@router.post("/{table_uid}/introspect/")
def introspect_meta_table(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    factory: sessionmaker[Session] = Depends(catalog_session_factory),
    sources: DataSourceProvider = Depends(data_source_provider),
    inspect_physical: Callable[..., dict[str, Any]] = Depends(physical_introspector),
) -> dict:
    try:
        snapshot = introspect_table(
            session_factory=factory,
            data_source_client=sources,
            actor=actor,
            table_uid=table_uid,
            authorize_operation=lambda _actor, _table: True,
            physical_introspect=inspect_physical,
        )
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=404, detail="MetaTable not found.") from exc
    except (DisconnectionError, InterfaceError, OperationalError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc
    except DataSourceIntegrationError as exc:
        raise HTTPException(status_code=503, detail="DataSource service is unavailable.") from exc
    except PhysicalIntrospectionError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    return {"ok": True, "meta_table_uid": str(table_uid), "introspection_snapshot": snapshot}

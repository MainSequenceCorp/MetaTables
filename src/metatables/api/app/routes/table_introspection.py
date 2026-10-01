"""Protected MetaTable physical introspection through the granted DataSource."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, TimeoutError
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session, catalog_session_factory
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIntrospectionError,
    introspect_physical_table,
)
from metatables.api.backend.backends.relation_tables import RelationError
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
)
from metatables.api.backend.operations.introspect_table import introspect_table
from metatables.api.backend.persistence.models import MetaTable

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def data_source_provider(request: Request, session: Session = Depends(catalog_session)) -> DataSourceProvider:
    """Use the already configured local or hosted DataSource boundary."""
    from metatables.api.app.runtime import data_source_provider as runtime_data_sources
    try:
        provider = runtime_data_sources(request.app.state.runtime)
        from metatables.api.backend.integrations.catalog_data_sources import (
            CatalogDataSourceProvider,
        )
        if request.app.state.runtime.bootstrap is not None and isinstance(provider, CatalogDataSourceProvider):
            return CatalogDataSourceProvider(provider.session_factory, provider.credentials,
                                             binding=provider.binding, session=session)
        return provider
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(status_code=503, detail='DataSource service is unavailable.') from exc
    except DataSourceAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc


def physical_introspector() -> Callable[..., dict[str, Any]]:
    return introspect_physical_table


@router.post("/{table_uid}/introspect/")
def introspect_meta_table(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    inspect_physical: Callable[..., dict[str, Any]] = Depends(physical_introspector),
) -> dict:
    from contextlib import nullcontext
    try:
        snapshot = introspect_table(
            session_factory=lambda: nullcontext(session),
            data_source_client=sources,
            actor=actor,
            table_uid=table_uid,
            authorize_operation=lambda _actor, _table: True,
            physical_introspect=inspect_physical,
        )
    except DataSourceAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=404, detail="MetaTable not found.") from exc
    except (DisconnectionError, InterfaceError, OperationalError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc
    except DataSourceIntegrationError as exc:
        raise HTTPException(status_code=503, detail="DataSource service is unavailable.") from exc
    except RelationError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code}) from None
    except PhysicalIntrospectionError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    session.commit()
    return {"ok": True, "meta_table_uid": str(table_uid), "introspection_snapshot": snapshot}

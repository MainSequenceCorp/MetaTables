"""Import physical metadata and read a granted relation without accepting SQL."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.contracts import (
    PhysicalConnectionUnavailable,
    SQLExecutionError,
)
from metatables.api.backend.backends.relation_tables import RelationError
from metatables.api.backend.contracts.relation_import import (
    ImportRelations,
    ImportResult,
    ReadRelation,
    RelationDiscovery,
    RelationRows,
)
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.credential_store import CredentialStoreError
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.operations.import_relations import (
    discover_import_relations,
    import_relations,
    read_relation,
)

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])
source_router = APIRouter(prefix="/data-sources", tags=["DataSources"])


def invoke(session, operation):
    try:
        return operation()
    except RelationError as exc:
        session.rollback()
        raise HTTPException(exc.status, {"code": exc.code}) from exc
    except CredentialStoreError as exc:
        session.rollback()
        raise HTTPException(503, {"code": exc.code, "detail": exc.message}) from exc
    except (DataSourceIntegrationError, DataSourceAdmissionError, SQLExecutionError) as exc:
        session.rollback()
        raise HTTPException(getattr(exc, "status_code", 409), {"code": exc.code}) from exc
    except PhysicalConnectionUnavailable as error:
        session.rollback()
        raise HTTPException(503, {"code": "relation_access_failed"}) from error
    except SQLAlchemyError as error:
        session.rollback()
        raise HTTPException(503, {"code": "relation_catalog_unavailable"}) from error
    except ValueError as error:
        session.rollback()
        raise HTTPException(422, {"code": "invalid_relation_contract"}) from error


@source_router.get("/{source_uid}/relations/", response_model=RelationDiscovery)
def discover_source_relations(
    source_uid: UUID,
    physical_schema: str | None = Query(default=None, max_length=128),
    session: Session = Depends(catalog_session),
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    sources=Depends(data_source_provider),
):
    return invoke(session, lambda: discover_import_relations(
        session, sources, actor, source_uid, physical_schema
    ))


@router.post("/import-from-data-source/", response_model=ImportResult)
def import_source(
    payload: ImportRelations,
    session: Session = Depends(catalog_session),
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    sources=Depends(data_source_provider),
):
    return invoke(session, lambda: import_relations(session, sources, actor, payload))


@router.post("/{table_uid}/read/", response_model=RelationRows)
def read_rows(
    table_uid: UUID,
    payload: ReadRelation,
    session: Session = Depends(catalog_session),
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    sources=Depends(data_source_provider),
):
    return invoke(session, lambda: read_relation(session, sources, actor, table_uid, payload))

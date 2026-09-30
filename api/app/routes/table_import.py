"""Import physical metadata and read a granted relation without accepting SQL."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.backend.backends.contracts import PhysicalConnectionUnavailable, SQLExecutionError
from api.backend.backends.relation_tables import RelationError
from api.backend.contracts.relation_import import (
    ImportRelations,
    ImportResult,
    ReadRelation,
    RelationDiscovery,
    RelationRows,
)
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.credential_store import CredentialStoreError
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.operations.import_relations import (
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
        raise HTTPException(exc.status, {"code": exc.code}) from None
    except CredentialStoreError as exc:
        session.rollback()
        raise HTTPException(503, {"code": exc.code, "detail": exc.message}) from None
    except (DataSourceIntegrationError, DataSourceAdmissionError, SQLExecutionError) as exc:
        session.rollback()
        raise HTTPException(getattr(exc, "status_code", 409), {"code": exc.code}) from None
    except PhysicalConnectionUnavailable:
        session.rollback()
        raise HTTPException(503, {"code": "relation_access_failed"}) from None
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(503, {"code": "relation_catalog_unavailable"}) from None
    except ValueError:
        session.rollback()
        raise HTTPException(422, {"code": "invalid_relation_contract"}) from None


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

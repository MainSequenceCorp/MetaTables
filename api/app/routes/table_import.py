"""Import physical metadata and read a granted relation without accepting SQL."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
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
    RelationRows,
)
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.operations.import_relations import import_relations, read_relation

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def invoke(session, operation):
    try:
        return operation()
    except RelationError as exc:
        session.rollback()
        raise HTTPException(exc.status, {"code": exc.code}) from None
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

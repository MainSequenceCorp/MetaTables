"""Read the registered table description and contract through table grants."""

from types import SimpleNamespace
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.operations.search_documents import build_search_document
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.api.backend.persistence.table_response import project_meta_tables

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


class TableSearchDocumentResponse(BaseModel):
    content: str


@router.get("/{table_uid}/search-document/")
@router.get("/{table_uid}/search-document", include_in_schema=False)
def get_table_search_document(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> TableSearchDocumentResponse:
    """Build a deterministic document from current, permission-filtered catalog metadata."""
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    if table is None:
        raise HTTPException(404, "MetaTable not found.")
    record = project_meta_tables(session, rows=(table,), actor=actor)[0]
    # Use the shared projection so foreign keys to inaccessible tables stay hidden.
    document_table = SimpleNamespace(
        physical_schema=record["physical_schema"],
        physical_table_name=record["physical_table_name"],
        identifier=record["identifier"],
        description=record["description"],
        management_mode=record["management_mode"],
        table_contract={
            "columns": record["columns"],
            "indexes": record["indexes_meta"],
            "foreign_keys": [
                dict(key, target_meta_table_uid=key["target_table_uid"])
                for key in record["foreign_keys"]
            ],
        },
    )
    return TableSearchDocumentResponse(
        content=build_search_document(document_table, namespace=record["namespace"]),
    )

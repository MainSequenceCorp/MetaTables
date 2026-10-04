"""Read one visible table's search document (ADR 0018)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.api.backend.search.documents import build_documents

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
    """The document search indexes; built from the table's own metadata, never other tables'."""
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    if table is None:
        raise HTTPException(404, "MetaTable not found.")
    return TableSearchDocumentResponse(content=build_documents(session, [table.uid])[table.uid])

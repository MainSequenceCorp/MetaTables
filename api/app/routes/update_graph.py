"""Read-only update dependency graph operations."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable, TimeIndexTable, UpdateNode
from api.backend.persistence.update_graph import dependency_priority_rows
from api.backend.persistence.updates import UpdateRepository

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class UpdateDependencyRequest(BaseModel):
    upstream_update_uid: UUID


class TableDependencyRequest(BaseModel):
    time_index_meta_table_uid: UUID


def _editable_update(
    session: Session, *, update_uid: UUID, actor: TrustedActorFacts
) -> UpdateNode:
    update = session.get(UpdateNode, update_uid)
    if (
        update is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    return update


@router.get("/{update_uid}/get-all-dependencies-update-priority/")
def get_all_dependencies_update_priority(
    update_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> list[dict]:
    try:
        rows = dependency_priority_rows(session, root_uid=update_uid, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if rows is None:
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    return rows


@router.delete("/{update_uid}/dependencies/")
def clear_dependencies(
    update_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Clear both dependency kinds under the existing output-table edit grant."""
    lock_environment(session, actor.environment_uid)
    _editable_update(session, update_uid=update_uid, actor=actor)
    try:
        result = UpdateRepository(session).clear_dependencies(update_uid=update_uid)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.") from exc
    return result


@router.post("/{update_uid}/update-dependencies/", status_code=204)
def connect_update_dependency(
    update_uid: UUID,
    payload: UpdateDependencyRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> Response:
    lock_environment(session, actor.environment_uid)
    _editable_update(session, update_uid=update_uid, actor=actor)
    _editable_update(session, update_uid=payload.upstream_update_uid, actor=actor)
    try:
        UpdateRepository(session).add_upstream_update(
            update_uid=update_uid, upstream_uid=payload.upstream_update_uid
        )
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


@router.post("/{update_uid}/table-dependencies/", status_code=204)
def connect_table_dependency(
    update_uid: UUID,
    payload: TableDependencyRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> Response:
    lock_environment(session, actor.environment_uid)
    _editable_update(session, update_uid=update_uid, actor=actor)
    table_uid = payload.time_index_meta_table_uid
    table = session.get(MetaTable, table_uid)
    if (
        table is None
        or table.organization_uid != actor.organization_uid
        or table.environment_uid != actor.environment_uid
        or session.get(TimeIndexTable, table_uid) is None
        or not GrantRepository(session).may_access_table(
            table_uid=table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    try:
        UpdateRepository(session).add_upstream_table(
            update_uid=update_uid, table_uid=table_uid
        )
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)

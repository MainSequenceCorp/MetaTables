"""Update-details HTTP operations for the mirrored public client."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import UpdateNode
from api.backend.persistence.updates import UpdateRepository

router = APIRouter(prefix="/time-index-table-update-details", tags=["TimeIndexTableUpdates"])
batch_router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class UpdateDetailsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active_update: bool | None = None
    update_pid: int | None = None
    error_on_last_update: bool | None = None
    last_update: datetime | None = None
    update_statistics: dict[str, Any] | None = None
    active_update_status: Literal["U", "S", "E", "Q", "I", "Q_L", "ST"] | None = None
    update_priority: int | None = None
    time_index_table_update_uid: UUID | None = None

    @model_validator(mode="after")
    def reject_null_for_required_fields(self) -> UpdateDetailsPatch:
        for name in (
            "active_update",
            "update_pid",
            "error_on_last_update",
            "active_update_status",
            "update_priority",
        ):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class BatchDetailsPatch(BaseModel):
    update_map: dict[str, dict[str, Any]]


@router.patch("/{update_uid}/")
def patch_update_details(
    update_uid: UUID,
    payload: UpdateDetailsPatch,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_environment(session, actor.environment_uid)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdateDetails not found.")
    values = payload.model_dump(exclude_unset=True)
    supplied_uid = values.pop("time_index_table_update_uid", None)
    if supplied_uid is not None and supplied_uid != update_uid:
        raise HTTPException(status_code=422, detail="Update UID does not match the URL.")
    try:
        details = UpdateRepository(session).patch_details(update_uid=update_uid, values=values)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "table_update_uid": str(update_uid),
        "active_update": details.active_update,
        "update_pid": details.update_pid,
        "error_on_last_update": details.error_on_last_update,
        "last_update": details.last_update,
        "update_statistics": details.update_statistics,
        "active_update_status": details.active_update_status,
        "update_priority": details.update_priority,
        "last_updated_by_user_uid": (
            str(details.last_updated_by_user_uid)
            if details.last_updated_by_user_uid is not None
            else None
        ),
    }


@batch_router.patch("/batch-set-end-of-execution/")
def batch_patch_update_details(
    payload: BatchDetailsPatch,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Apply all requested detail patches only when every update is editable."""
    if not payload.update_map:
        raise HTTPException(status_code=422, detail="update_map must not be empty.")
    patches = {}
    for update_hash, raw_values in payload.update_map.items():
        if not update_hash or len(update_hash) > 63:
            raise HTTPException(status_code=422, detail="Invalid update hash.")
        try:
            patch = UpdateDetailsPatch.model_validate(raw_values)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid update details patch.") from exc
        if "time_index_table_update_uid" in patch.model_fields_set:
            raise HTTPException(status_code=422, detail="Unknown update details field.")
        patches[update_hash] = patch.model_dump(exclude_unset=True)

    lock_environment(session, actor.environment_uid)
    updates = list(
        session.scalars(
            select(UpdateNode).where(
                UpdateNode.organization_uid == actor.organization_uid,
                UpdateNode.environment_uid == actor.environment_uid,
                UpdateNode.update_hash.in_(patches),
            )
        )
    )
    if len(updates) != len(patches) or any(
        not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
        for update in updates
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    try:
        repository = UpdateRepository(session)
        for update in updates:
            repository.patch_details(update_uid=update.uid, values=patches[update.update_hash])
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {}

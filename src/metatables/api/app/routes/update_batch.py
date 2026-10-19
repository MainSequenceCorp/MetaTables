"""Atomic update-state batch used by the public updater client."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.update_details import UpdateDetailsPatch
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    MetaTable,
    TimeIndexTable,
    UpdateDetails,
    UpdateNode,
)
from metatables.api.backend.persistence.table_response import project_meta_tables
from metatables.api.backend.persistence.updates import UpdateRepository

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class UpdateNodeReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: UUID
    node_type: Literal["time_index_table_update"]
    update_hash: str | None = None
    physical_table_name: str | None = None


class UpdateBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    update_nodes: list[UpdateNodeReference] = Field(max_length=500)
    update_details_kwargs: dict[str, Any] = Field(default_factory=dict)
    update_priority_dict: dict[str, int] | None = None


def _details_payload(details: UpdateDetails) -> dict:
    return {
        "table_update_uid": str(details.update_uid),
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


@router.post("/get-table-updates-and-set-updates/")
def get_table_updates_and_set_updates(
    payload: UpdateBatchRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Check the whole selection before writing any requested state."""
    requested = tuple(dict.fromkeys(node.uid for node in payload.update_nodes))
    if not requested:
        return {
            "table_updates": [],
            "time_indexed_profile_map": {},
            "state_data": {},
            "all_index_stats": {},
        }
    if len(requested) != len(payload.update_nodes):
        raise HTTPException(status_code=422, detail="Duplicate update UID.")
    try:
        details_patch = UpdateDetailsPatch.model_validate(payload.update_details_kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid update details patch.") from exc
    if "time_index_table_update_uid" in details_patch.model_fields_set:
        raise HTTPException(status_code=422, detail="Update UID cannot be patched in a batch.")
    priority_by_uid: dict[UUID, int] = {}
    for raw_uid, priority in (payload.update_priority_dict or {}).items():
        try:
            uid = UUID(raw_uid)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid update priority UID.") from exc
        if uid not in requested or isinstance(priority, bool):
            raise HTTPException(status_code=422, detail="Update priority target is not selected.")
        priority_by_uid[uid] = priority

    lock_catalog(session)
    updates = {
        update.uid: update
        for update in session.scalars(select(UpdateNode).where(UpdateNode.uid.in_(requested)))
    }
    if len(updates) != len(requested) or any(
        not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters"
        )
        for update in updates.values()
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    try:
        repository = UpdateRepository(session)
        fields = details_patch.model_dump(exclude_unset=True)
        for uid in requested:
            patch = dict(fields)
            if uid in priority_by_uid:
                patch["update_priority"] = priority_by_uid[uid]
            if patch:
                repository.patch_details(update_uid=uid, values=patch)
        output_uids = tuple(dict.fromkeys(updates[uid].output_table_uid for uid in requested))
        tables = tuple(
            session.scalars(select(MetaTable).where(MetaTable.uid.in_(output_uids)))
        )
        if len(tables) != len(output_uids):
            raise CatalogInvariantError("Output time-index table is missing")
        projected = {
            UUID(row["uid"]): row
            for row in project_meta_tables(session, rows=tables, actor=actor)
        }
        time_tables = {
            row.meta_table_uid: row
            for row in session.scalars(
                select(TimeIndexTable).where(TimeIndexTable.meta_table_uid.in_(output_uids))
            )
        }
        details = {
            row.update_uid: row
            for row in session.scalars(select(UpdateDetails).where(UpdateDetails.update_uid.in_(requested)))
        }
        if len(details) != len(requested) or len(time_tables) != len(output_uids):
            raise CatalogInvariantError("Update state is incomplete")
        result = {
            "table_updates": [],
            "time_indexed_profile_map": {},
            "state_data": {},
            "all_index_stats": {},
        }
        for uid in requested:
            update = updates[uid]
            table = time_tables[update.output_table_uid]
            output = projected[update.output_table_uid]
            state = _details_payload(details[uid])
            stats = table.index_stats if isinstance(table.index_stats, dict) else {}
            result["table_updates"].append(
                {
                    "uid": str(uid),
                    "update_hash": update.update_hash,
                    "build_configuration": update.build_configuration,
                    "ogm_dependencies_linked": update.ogm_dependencies_linked,
                    "all_dependencies_update_priority": update.all_dependencies_update_priority,
                    "output_table": output,
                    "labels": [],
                    "table_updater_source_code_git_hash": update.table_updater_source_code_git_hash,
                    "table_updater_source_code": None,
                    "update_details": state,
                }
            )
            result["time_indexed_profile_map"][str(uid)] = output.get(
                "time_indexed_profile"
            )
            result["state_data"][str(uid)] = state
            result["all_index_stats"][str(uid)] = {"multi_index_stats": stats}
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return result

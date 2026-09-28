"""Register an updater node against an editable local output table."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.update_crud import source_code_url
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.labels import LabelRepository
from api.backend.persistence.models import MetaTable, TimeIndexTable, UpdateDetails
from api.backend.persistence.table_response import project_meta_tables
from api.backend.persistence.updates import UpdateRepository
from metatables.update_configuration_contract import validate_canonical_configuration

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class UpdateRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    update_hash: str = Field(min_length=1, max_length=63)
    output_table_uid: UUID
    build_configuration: dict[str, Any]
    current_code_repository_branch_uid: UUID | None = None
    table_updater_source_code_git_hash: str | None = None
    table_updater_source_code: str | None = Field(default=None, max_length=1024)


@router.post("/get-or-create/")
def get_or_create_update(
    payload: UpdateRegistrationRequest,
    response: Response,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    table = session.get(MetaTable, payload.output_table_uid)
    if (
        table is None
        or table.organization_uid != actor.organization_uid
        or table.environment_uid != actor.environment_uid
        or session.get(TimeIndexTable, payload.output_table_uid) is None
        or not GrantRepository(session).may_access_table(
            table_uid=payload.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    try:
        validate_canonical_configuration(payload.build_configuration)
        update, created = UpdateRepository(session).get_or_create_update(
            output_table_uid=payload.output_table_uid,
            update_hash=payload.update_hash,
            build_configuration=payload.build_configuration,
            code_repository_branch_uid=payload.current_code_repository_branch_uid,
            source_code_git_hash=payload.table_updater_source_code_git_hash,
            source_code_ref=payload.table_updater_source_code,
        )
        output = project_meta_tables(session, rows=(table,), actor=actor)[0]
        details = session.get(UpdateDetails, update.uid)
        labels = LabelRepository(session).list_for_target(
            kind="update_node", target_uid=update.uid, organization_uid=actor.organization_uid
        )
        result = {
            "uid": str(update.uid),
            "update_hash": update.update_hash,
            "build_configuration": update.build_configuration,
            "table_updater_source_code_git_hash": update.table_updater_source_code_git_hash,
            "table_updater_source_code": source_code_url(update.table_updater_source_code_ref),
            "update_details": {
                "table_update_uid": str(update.uid),
                "active_update": details.active_update,
                "update_pid": details.update_pid,
                "error_on_last_update": details.error_on_last_update,
                "last_update": details.last_update,
                "update_statistics": details.update_statistics,
                "active_update_status": details.active_update_status,
                "update_priority": details.update_priority,
                "last_updated_by_user_uid": (
                    str(details.last_updated_by_user_uid) if details.last_updated_by_user_uid else None
                ),
            } if details is not None else None,
            "ogm_dependencies_linked": update.ogm_dependencies_linked,
            "output_table": output,
            "labels": [label.name for label in labels],
        }
        session.commit()
    except (CatalogInvariantError, TypeError, ValueError) as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.status_code = 201 if created else 200
    return result

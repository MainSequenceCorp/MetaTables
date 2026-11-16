"""Edit locally owned MetaTable metadata without changing its physical binding."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_response import project_table_response
from metatables.api.backend.contracts.table_contracts import (
    ContractValidationError,
    normalize_table_contract,
)
from metatables.api.backend.domain.catalog_rules import CatalogAccessError, CatalogInvariantError
from metatables.api.backend.domain.label_rules import LabelInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.operations.table_namespaces import (
    LastNamespaceError,
    change_table_namespaces,
)
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.memberships import namespaces_by_table
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
    TimeIndexTable,
)
from metatables.api.backend.persistence.projections import (
    materialize_contract_projection,
    resolved_foreign_key_targets,
)

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


class MetaTableMetadataPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: str | None = Field(default=None, max_length=255)
    description: str | None = None
    labels: list[str] | None = None
    protect_from_deletion: bool | None = None
    table_contract: dict | None = None


@router.patch("/{table_uid}/")
def patch_meta_table(
    table_uid: UUID,
    request: Request,
    payload: MetaTableMetadataPatch,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_catalog(session)
    table = session.get(MetaTable, table_uid, with_for_update=True)
    if (
        table is None or not GrantRepository(session).may_access_table(table_uid=table_uid, actor=actor, action="tables.update")
    ):
        raise HTTPException(status_code=404, detail="MetaTable not found.")
    fields = payload.model_fields_set
    try:
        if "identifier" in fields:
            table.identifier = (payload.identifier or "").strip() or None
        if "description" in fields:
            table.description = payload.description
        if "labels" in fields:
            LabelRepository(session).mutate_target(
                kind="meta_table",
                target_uid=table_uid,
                mode="replace",
                names=payload.labels or (),
                created_by_user_uid=actor.user_uid,
            )
        if "table_contract" in fields:
            if payload.table_contract is None:
                raise CatalogInvariantError("table_contract must be an object")
            contract = normalize_table_contract(
                payload.table_contract, management_mode=table.management_mode
            )
            physical = contract.get("physical") or {}
            if physical.get("schema") and physical["schema"] != table.physical_schema:
                raise CatalogInvariantError("table_contract.physical.schema must match physical_schema")
            if physical.get("table_name") and physical["table_name"] != table.physical_table_name:
                raise CatalogInvariantError("table_contract.physical.table_name must match physical_table_name")
            time_index = session.get(TimeIndexTable, table_uid)
            if time_index is not None:
                column_names = {column["name"] for column in contract["columns"]}
                if not set(time_index.index_names) <= column_names:
                    raise CatalogInvariantError("Time-index columns must remain in table_contract")
            incoming = tuple(session.scalars(
                select(MetaTableForeignKey).where(MetaTableForeignKey.target_table_uid == table_uid)
            ))
            new_columns = {column["name"]: column for column in contract["columns"]}
            unique_sets = {
                tuple(index["columns"])
                for index in contract["indexes"] if index["unique"]
            }
            primary = tuple(column["name"] for column in contract["columns"] if column["primary_key"])
            if primary:
                unique_sets.add(primary)
            unique_sets.update((name,) for name, column in new_columns.items() if column["unique"])
            for edge in incoming:
                if tuple(edge.target_columns) not in unique_sets:
                    raise CatalogInvariantError("Contract change would invalidate an inbound foreign key")
            targets = resolved_foreign_key_targets(
                session,
                data_source_uid=table.data_source_uid,
                contract=contract,
            )
            session.execute(delete(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid == table_uid))
            session.execute(delete(MetaTableIndex).where(MetaTableIndex.meta_table_uid == table_uid))
            session.execute(delete(MetaTableColumn).where(MetaTableColumn.meta_table_uid == table_uid))
            session.flush()
            table.table_contract = contract
            table.contract_version = contract["version"]
            materialize_contract_projection(
                session, table=table, contract=contract, foreign_key_targets=targets
            )
        if "protect_from_deletion" in fields:
            if payload.protect_from_deletion is None:
                raise CatalogInvariantError("protect_from_deletion must be a boolean")
            table.protect_from_deletion = (
                payload.protect_from_deletion
                or table.schema_management_mode == "alembic_managed"
            )
        session.flush()
        result = project_table_response(request, session, rows=(table,), actor=actor)[0]
        session.commit()
    except (CatalogInvariantError, ContractValidationError, LabelInvariantError) as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail="MetaTable metadata conflicts with an existing record.") from exc
    return result


class NamespaceChanges(BaseModel):
    """Namespaces to add the table to and to remove it from, applied together (ADR 0028)."""

    model_config = ConfigDict(extra="forbid")

    add: list[str] = Field(default_factory=list, max_length=50)
    remove: list[str] = Field(default_factory=list, max_length=50)


@router.post("/{table_uid}/namespaces/changes/")
def change_meta_table_namespaces(
    table_uid: UUID,
    payload: NamespaceChanges,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Add the table to existing namespaces and remove it from others; returns its namespaces.

    Adding needs ``tables.update`` on the table and ``tables.create`` on the namespace;
    removing needs ``tables.create`` on the namespace. Memberships added here are
    ``manual``: no registration removes them.
    """
    lock_catalog(session)
    table = session.get(MetaTable, table_uid, with_for_update=True)
    if table is None or not GrantRepository(session).may_access_table(table_uid=table_uid, actor=actor):
        raise HTTPException(status_code=404, detail="MetaTable not found.")
    try:
        changed = change_table_namespaces(session, actor, table, add=payload.add, remove=payload.remove)
        namespaces = namespaces_by_table(session, [table_uid])[table_uid]
        session.commit()
    except CatalogAccessError as exc:
        session.rollback()
        raise HTTPException(status_code=403, detail=exc.detail) from exc
    except LastNamespaceError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc)}) from exc
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"uid": str(table_uid), "namespaces": namespaces, "namespace_changes": changed}

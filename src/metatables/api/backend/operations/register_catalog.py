"""Catalog half of table registration; HTTP admission and physical DDL are external."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.api.backend.domain.catalog_rules import (
    CatalogInvariantError,
    TableRegistration,
    TimeIndexSpec,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    Namespace,
    TimeIndexTable,
)


@dataclass(frozen=True)
class CatalogRegistrationResult:
    table: MetaTable
    created: bool
    matched_by: str | None


def time_index_spec_from_contract(
    payload: Mapping[str, Any], contract: Mapping[str, Any]
) -> TimeIndexSpec:
    authoring = contract.get("authoring") or {}
    profile = authoring.get("time_indexed") if isinstance(authoring, Mapping) else {}
    profile = profile if isinstance(profile, Mapping) else {}
    time_name = payload.get("time_index_name") or profile.get("time_index_name")
    if not isinstance(time_name, str) or not time_name.strip():
        raise CatalogInvariantError("time_index_name is required")
    time_name = time_name.strip()
    layout = profile.get("storage_layout") or {}
    dimensions = list(layout.get('identity_dimensions', []))
    primary_names = [item['name'] for item in contract['columns'] if item.get('primary_key')]
    unique_names = next((item['columns'] for item in contract.get('indexes', [])
                         if item.get('unique') and time_name in item.get('columns', [])), [])
    inferred = primary_names if time_name in primary_names else unique_names
    names = profile.get('index_names') or [time_name, *(dimensions or [n for n in inferred if n != time_name])]
    if not isinstance(names, (list, tuple)) or not names or names[0] != time_name:
        raise CatalogInvariantError("Time-index names must start with time_index_name")
    columns = {item["name"]: item for item in contract["columns"]}
    if not set(names) <= set(columns):
        raise CatalogInvariantError("Time-index columns must exist in table_contract")
    return TimeIndexSpec(
        time_index_name=time_name,
        index_names=tuple(names),
        columns_by_name=columns,
        storage_layout=profile.get("storage_layout"),
        cadence=payload.get("cadence") or profile.get("cadence"),
    )


DESCRIPTIVE_COLUMN_FIELDS = ("label", "description", "logical_name")


def update_descriptive_metadata(session: Session, table: MetaTable, *, payload: Mapping[str, Any],
                                contract: Mapping[str, Any], actor: TrustedActorFacts) -> None:
    """Copy non-empty descriptions, labels and column metadata from a registration request.

    Identity, namespace and physical binding never change here. Empty values keep
    the catalog's, so a request without descriptions does not erase them.
    """
    description = payload.get("description")
    if isinstance(description, str) and description.strip():
        table.description = description
    labels = payload.get("labels") or []
    if labels:
        LabelRepository(session).mutate_target(
            kind="meta_table", target_uid=table.uid, mode="replace",
            names=labels, created_by_user_uid=actor.user_uid,
        )
    incoming = {column["name"]: column for column in contract.get("columns") or ()}
    current = table.table_contract or {}
    columns = [
        {**column, **{key: incoming[column.get("name")][key] for key in DESCRIPTIVE_COLUMN_FIELDS
                      if incoming.get(column.get("name"), {}).get(key)}}
        for column in current.get("columns") or ()
    ]
    if columns == list(current.get("columns") or ()):
        return
    table.table_contract = {**current, "columns": columns}
    for row in session.scalars(select(MetaTableColumn).where(MetaTableColumn.meta_table_uid == table.uid)):
        for key in DESCRIPTIVE_COLUMN_FIELDS:
            value = incoming.get(row.name, {}).get(key)
            if value:
                setattr(row, key, value)
    session.flush()


def register_catalog_entry(
    *,
    session: Session,
    actor: TrustedActorFacts,
    source: RuntimeDataSource,
    payload: Mapping[str, Any],
    time_indexed: bool,
    allow_new: bool,
    update_metadata: bool = True,
) -> CatalogRegistrationResult:
    """Register or resolve a row without touching its physical relation.

    The caller must authorize *new* table creation and pass that decision as
    ``allow_new``. Existing rows always require the local edit grant. This
    function never replaces or drops an existing physical table. Registering an
    existing row updates its descriptive metadata from the request unless
    ``update_metadata`` is false (ADR 0018).
    """
    try:
        requested_source_uid = UUID(str(payload.get("data_source_uid")))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CatalogInvariantError("data_source_uid is required") from exc
    if requested_source_uid != source.uid:
        raise CatalogInvariantError("DataSource UID does not match resolved source")
    management_mode = payload.get("management_mode")
    if time_indexed:
        if management_mode not in (None, "platform_managed"):
            raise CatalogInvariantError("TimeIndexMetaTable registration must be platform managed")
        management_mode = "platform_managed"
    if management_mode not in ("platform_managed", "external_registered"):
        raise CatalogInvariantError("Invalid management_mode")
    schema_management = payload.get("schema_management") or {}
    if not isinstance(schema_management, Mapping):
        raise CatalogInvariantError("schema_management must be an object")
    schema_mode = schema_management.get("mode") or (
        "external_registered" if management_mode == "external_registered" else "backend_managed"
    )
    if schema_mode not in ("external_registered", "backend_managed", "alembic_managed"):
        raise CatalogInvariantError("Invalid schema management mode")
    raw_contract = payload.get("table_contract")
    if not isinstance(raw_contract, Mapping):
        raise CatalogInvariantError("table_contract must be an object")
    raw_physical = raw_contract.get("physical") or {}
    if not isinstance(raw_physical, Mapping):
        raise CatalogInvariantError("table_contract.physical must be an object")
    from metatables.api.backend.backends.registry import backend_for
    catalog = backend_for(source).catalog
    schema = catalog.registration_schema(source, payload.get("physical_schema") or raw_physical.get("schema"))
    name = payload.get("physical_table_name") or raw_physical.get("table_name")
    if not name and management_mode == 'platform_managed':
        identifier = payload.get('identifier')
        existing_identifier = session.scalar(select(MetaTable).where(
            MetaTable.identifier == identifier,
        )) if identifier else None
        if existing_identifier is not None:
            if existing_identifier.data_source_uid != source.uid:
                raise CatalogInvariantError('Identifier is registered on another DataSource')
            name = existing_identifier.physical_table_name
        else:
            name = 'mt_' + uuid4().hex
    if not isinstance(name, str) or not name.strip():
        raise CatalogInvariantError('physical_table_name is required')
    name = name if management_mode == "external_registered" else name.strip()
    if raw_physical.get("schema") and catalog.registration_schema(source, raw_physical["schema"]) != schema:
        raise CatalogInvariantError("physical_schema conflicts with table_contract")
    if raw_physical.get("table_name") not in (None, "", name):
        raise CatalogInvariantError("physical_table_name conflicts with table_contract")
    contract_input = dict(raw_contract)
    contract_input["physical"] = {
        **raw_physical, "schema": schema,
        "table_name": name if management_mode == "external_registered" else None,
    }
    contract = normalize_table_contract(contract_input, management_mode=management_mode)
    time_index_spec = (
        time_index_spec_from_contract(payload, contract) if time_indexed else None
    )
    lock_catalog(session)
    existing = session.scalar(select(MetaTable).where(
        MetaTable.data_source_uid == source.uid,
        MetaTable.physical_schema == schema,
        MetaTable.physical_table_name == name,
    ).with_for_update())
    if existing is not None:
        if not GrantRepository(session).may_access_table(table_uid=existing.uid, actor=actor, edit=True):
            raise CatalogInvariantError("MetaTable is not editable")
        if existing.management_mode != management_mode or (existing.kind == "time_index") != time_indexed:
            raise CatalogInvariantError("Existing MetaTable has incompatible kind or management mode")
        if time_index_spec is not None:
            current_spec = session.get(TimeIndexTable, existing.uid)
            if (current_spec is None or current_spec.time_index_name != time_index_spec.time_index_name
                or current_spec.index_names != list(time_index_spec.index_names)
                or current_spec.storage_layout != time_index_spec.normalized_layout()):
                raise CatalogInvariantError('Existing time-indexed profile conflicts with requested contract')
        if update_metadata:
            update_descriptive_metadata(session, existing, payload=payload, contract=contract, actor=actor)
        return CatalogRegistrationResult(table=existing, created=False, matched_by='physical_table_name')
    if not allow_new:
        raise CatalogInvariantError("New MetaTable registration is not authorized")
    namespace_uid: UUID | None = None
    namespace_name = payload.get("namespace")
    repository = CatalogRepository(session)
    if isinstance(namespace_name, str) and namespace_name.strip():
        namespace = session.scalar(select(Namespace).where(Namespace.name == namespace_name.strip().lower()))
        if not actor.is_admin and (namespace is None or not GrantRepository(session).may_assign_namespace(namespace_uid=namespace.uid, actor=actor)):
            raise CatalogInvariantError("Writer access to the destination namespace is required")
        namespace, _ = repository.get_or_create_namespace(
            name=namespace_name,
        )
        namespace_uid = namespace.uid
    alembic = schema_management.get("alembic") or {}
    if not isinstance(alembic, Mapping):
        raise CatalogInvariantError("schema_management.alembic must be an object")
    registration = TableRegistration(
        data_source_uid=source.uid,
        physical_table_name=name,
        physical_schema=schema,
        management_mode=management_mode,
        schema_management_mode=schema_mode,
        provisioning_status="active" if management_mode == "external_registered" else "reserved",
        table_contract=contract,
        identifier=payload.get("identifier"),
        namespace_uid=namespace_uid,
        description=payload.get("description"),
        migration_package=alembic.get("package"),
        migration_namespace=alembic.get("migration_namespace"),
        migration_provider_key=alembic.get("provider_key"),
        time_index=time_index_spec,
    )
    table = repository.register_table(registration)
    table.protect_from_deletion = (
        table.protect_from_deletion
        or bool(payload.get("protect_from_deletion", False))
    )
    GrantRepository(session).set_table_grant(
        table_uid=table.uid,
        principal_kind="user",
        principal_uid=actor.user_uid,
        can_view=True,
        can_edit=True,
        granted_by_user_uid=actor.user_uid,
    )
    labels = payload.get("labels") or []
    if not isinstance(labels, list):
        raise CatalogInvariantError("labels must be a list")
    if labels:
        LabelRepository(session).mutate_target(
            kind="meta_table", target_uid=table.uid,
            mode="replace",
            names=labels, created_by_user_uid=actor.user_uid,
        )
    session.flush()
    return CatalogRegistrationResult(table=table, created=True, matched_by=None)

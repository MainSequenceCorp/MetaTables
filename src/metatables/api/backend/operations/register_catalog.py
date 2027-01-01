"""Catalog half of table registration; HTTP admission and physical DDL are external."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.api.backend.domain.catalog_rules import (
    CatalogAccessError,
    CatalogInvariantError,
    TableRegistration,
    TimeIndexSpec,
    namespace_name,
)
from metatables.api.backend.domain.permission_rules import (
    TrustedActorFacts,
    allowing,
    editor_grantee,
    is_workload,
)
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource
from metatables.api.backend.operations.namespaces import (
    admit_namespace,
    external_namespace,
    managed_relation,
)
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
    encrypted = [name for name in names if columns[name].get("encryption")]
    if encrypted:
        raise CatalogInvariantError(
            f"Time-index columns cannot be encrypted: {encrypted} (ADR 0025)"
        )
    return TimeIndexSpec(
        time_index_name=time_name,
        index_names=tuple(names),
        columns_by_name=columns,
        storage_layout=profile.get("storage_layout"),
        cadence=payload.get("cadence") or profile.get("cadence"),
    )


DESCRIPTIVE_COLUMN_FIELDS = ("label", "description", "logical_name")


def not_editable(session: Session, table: MetaTable, *, actor: TrustedActorFacts,
                 requested_namespace: str | None) -> CatalogAccessError:
    """Refuse re-registration with a recovery path, revealing only what the caller may read.

    The table's namespace is named when the caller asked for it or can see the
    table; its owners only when the caller can see the table (ADR 0024).
    """
    grants = GrantRepository(session)
    caller = str(actor.user_uid)
    visible = grants.may_access_table(table_uid=table.uid, actor=actor)
    namespace = session.get(Namespace, table.namespace_uid) if table.namespace_uid else None
    context = {"caller_user_uid": caller, "action": "tables.update"}
    grantee, how, branch = editor_grantee(actor)
    if branch is not None:
        context["caller_branch_uid"] = str(branch)
    if namespace is not None and (visible or namespace.name == requested_namespace):
        context["namespace"] = namespace.name
        recovery = f"Ask an owner of namespace {namespace.name!r} to grant {grantee} editor on it{how}"
    else:
        recovery = f"Ask an owner of the table to grant {grantee} editor{how}"
    if visible:
        context["owners"] = [
            {key: item[key] for key in ("principal_kind", "principal_uid", "source")}
            for item in grants.contributions(table=table) if item["role"] == "owner"
        ]
    return CatalogAccessError(
        "table_not_editable",
        f"The table is already registered and caller {caller} lacks tables.update on it. "
        f"{recovery}, or ask an admin.",
        **context,
    )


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
    # A registration that declares a column encrypted (ADR 0025) marks it; one that
    # does not, such as an updater's dtype map, leaves the mark alone. Only the
    # application's migration (finalization) clears it.
    columns = [
        {**column, **{key: incoming[column.get("name")][key] for key in (*DESCRIPTIVE_COLUMN_FIELDS, "encryption")
                      if incoming.get(column.get("name"), {}).get(key)}}
        for column in current.get("columns") or ()
    ]
    if columns == list(current.get("columns") or ()):
        return
    table.table_contract = {**current, "columns": columns}
    fragments = {column["name"]: column for column in columns}
    for row in session.scalars(select(MetaTableColumn).where(MetaTableColumn.meta_table_uid == table.uid)):
        for key in DESCRIPTIVE_COLUMN_FIELDS:
            value = incoming.get(row.name, {}).get(key)
            if value:
                setattr(row, key, value)
        if incoming.get(row.name, {}).get("encryption") and fragments[row.name] != row.contract_fragment:
            row.contract_fragment = fragments[row.name]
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
    external = management_mode == "external_registered"
    declared = payload.get("namespace")
    if declared is not None and not isinstance(declared, str):
        raise CatalogInvariantError("namespace must be a name")
    requested_schema = payload.get("physical_schema") or raw_physical.get("schema")
    name = payload.get("physical_table_name") or raw_physical.get("table_name")
    if raw_physical.get("schema") and raw_physical["schema"] != requested_schema:
        raise CatalogInvariantError("physical_schema conflicts with table_contract")
    if raw_physical.get("table_name") not in (None, "", name):
        raise CatalogInvariantError("physical_table_name conflicts with table_contract")
    if not external and not name:
        identifier = payload.get('identifier')
        known = session.scalar(select(MetaTable).where(
            MetaTable.identifier == identifier,
        )) if identifier else None
        if known is not None:
            if known.data_source_uid != source.uid:
                raise CatalogInvariantError('Identifier is registered on another DataSource')
            requested_schema, name = known.physical_schema, known.physical_table_name
        else:
            name = 'mt_' + uuid4().hex
    if not isinstance(name, str) or not name.strip():
        raise CatalogInvariantError('physical_table_name is required')
    if external:
        schema = catalog.external_schema(source, requested_schema)
        namespace = external_namespace(catalog, source, declared=declared, schema=schema, table=name)
    else:
        namespace = namespace_name(declared) if declared and declared.strip() else None
        schema, name = managed_relation(
            catalog, source, namespace=namespace, schema=requested_schema, table=name.strip())
    contract_input = dict(raw_contract)
    contract_input["physical"] = {
        **raw_physical, "schema": schema,
        "table_name": name if external else None,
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
        current = allowing(actor, lambda candidate: GrantRepository(session).may_access_table(
            table_uid=existing.uid, actor=candidate, action="tables.update"))
        if current is None:
            raise not_editable(session, existing, actor=actor, requested_namespace=namespace)
        actor = current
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
    identifier = payload.get("identifier")
    if identifier and session.scalar(select(MetaTable.uid).where(MetaTable.identifier == identifier)):
        # Not a 503 from the unique index: the caller can act on it (MetaTables #192).
        raise CatalogInvariantError(
            f"Identifier {identifier} is already in use."
            + (" A table renamed in a revision keeps its MetaTable when the revision renames it "
               "with op.rename_table; autogenerate writes a drop and a create instead (ADR 0037)."
               if schema_mode == "alembic_managed" else ""))
    namespace_uid: UUID | None = None
    if namespace is not None:
        actor, row = admit_namespace(session, actor, source_uid=source.uid, name=namespace, external=external)
        namespace_uid = row.uid
    elif is_workload(actor):
        caller = str(actor.user_uid)
        raise CatalogAccessError(
            "namespace_required",
            f"Workload {caller} creates tables only in a namespace where it holds tables.create. "
            "Set the table's namespace.",
            caller_user_uid=caller,
        )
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
        created_by_user_uid=actor.user_uid,
    )
    table = CatalogRepository(session).register_table(registration)
    table.protect_from_deletion = (
        table.protect_from_deletion
        or bool(payload.get("protect_from_deletion", False))
    )
    if namespace_uid is None:
        # A table in a namespace is covered by the namespace's roles and gets no binding;
        # a person who creates one outside any namespace owns it (ADR 0024).
        GrantRepository(session).set_table_grant(
            table_uid=table.uid,
            principal_kind="user",
            principal_uid=actor.user_uid,
            role="owner",
            granted_by_user_uid=actor.user_uid,
            source="creator",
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

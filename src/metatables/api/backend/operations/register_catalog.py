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
    normalize_namespace_name,
)
from metatables.api.backend.domain.permission_rules import (
    TrustedActorFacts,
    allowing,
    editor_grantee,
    is_workload,
    own_branch,
)
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository, owning_branch
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.memberships import namespace_names
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    Namespace,
    NamespaceGrant,
    TimeIndexTable,
)


@dataclass(frozen=True)
class CatalogRegistrationResult:
    table: MetaTable
    created: bool
    matched_by: str | None
    # Declared namespaces an existing table is not in. Registering a table again never
    # changes its namespaces (ADR 0028); the answer says which ones it left out.
    namespaces_not_applied: tuple[str, ...] = ()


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


def declared_namespaces(value: Any) -> list[str]:
    """The normalized, distinct namespace names a request declares, in its order."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(name, str) for name in value):
        raise CatalogInvariantError("namespaces must be a list of names")
    return list(dict.fromkeys(normalize_namespace_name(name) for name in value if name.strip()))


def not_editable(session: Session, table: MetaTable, *, actor: TrustedActorFacts,
                 requested_namespaces: list[str]) -> CatalogAccessError:
    """Refuse re-registration with a recovery path, revealing only what the caller may read.

    A namespace of the table is named when the caller asked for it or can see the
    table; the owners only when the caller can see the table (ADR 0024).
    """
    grants = GrantRepository(session)
    caller = str(actor.user_uid)
    visible = grants.may_access_table(table_uid=table.uid, actor=actor)
    names = [name for name in namespace_names(session, table.uid) if visible or name in requested_namespaces]
    context = {"caller_user_uid": caller, "action": "tables.update"}
    grantee, how, branch = editor_grantee(actor)
    if branch is not None:
        context["caller_branch_uid"] = str(branch)
    if names:
        context["namespaces"] = names
        listed = " or ".join(repr(name) for name in names)
        recovery = f"Ask an owner of namespace {listed} to grant {grantee} editor on it{how}"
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


def namespace_owners(session: Session, namespace: Namespace, actor: TrustedActorFacts) -> list[dict]:
    """The namespace's owners, when the caller can see the namespace."""
    if session.scalar(select(Namespace.uid).where(
            Namespace.uid == namespace.uid, GrantRepository.namespace_view_predicate(actor))) is None:
        return []
    return [{"principal_kind": grant.principal_kind, "principal_uid": str(grant.principal_uid)}
            for grant in session.scalars(select(NamespaceGrant).where(
                NamespaceGrant.namespace_uid == namespace.uid, NamespaceGrant.access_level == "owner"))]


def admit_namespaces(session: Session, actor: TrustedActorFacts, names: list[str], *,
                     create_missing: bool = True) -> tuple[TrustedActorFacts, list[Namespace]]:
    """The namespaces ``names``, once the caller holds ``tables.create`` on each (ADR 0028).

    Every existing namespace is checked before any missing one is created, so a refusal
    writes nothing. A missing namespace is created by whoever puts a table into it
    (ADR 0024): a person owns it; a workload gets editor, and the people who manage that
    workload manage the namespace's access.
    """
    caller = str(actor.user_uid)
    grants = GrantRepository(session)
    found = {row.name: row for row in session.scalars(select(Namespace).where(Namespace.name.in_(names)))}
    for name in names:
        namespace = found.get(name)
        if namespace is None:
            if not create_missing:
                raise CatalogInvariantError(f"Namespace {name!r} does not exist")
            continue
        current = allowing(actor, lambda candidate, uid=namespace.uid: grants.may_access_namespace(
            namespace_uid=uid, actor=candidate, action="tables.create"))
        if current is None:
            grantee, how, branch = editor_grantee(actor)
            owner = owning_branch(session, namespace.uid)
            if owner is not None:
                # Another application's namespace: its tables are that branch's (#182).
                recovery = (f"Namespace {name!r} is owned by branch {owner}, another application's. "
                            f"Put the table in a namespace of your own, or ask an owner of {name!r} to "
                            f"share it with {grantee}{how}.")
            else:
                recovery = (f"Ask an owner of the namespace, or a manager of the workload that created it, "
                            f"to grant {grantee} editor on it{how}.")
            raise CatalogAccessError(
                "namespace_access_required",
                f"Caller {caller} lacks tables.create on namespace {name!r}. {recovery}",
                caller_user_uid=caller, namespace=name, action="tables.create",
                owners=namespace_owners(session, namespace, actor),
                **({"caller_branch_uid": str(branch)} if branch is not None else {}),
                **({"owning_branch_uid": str(owner)} if owner is not None else {}),
            )
        actor = current
    missing = [name for name in names if name not in found]
    workload = bool(missing) and is_workload(actor)
    # A workload's branch owns what it creates (#182); a workload with none, such as an
    # external workload, gets editor itself.
    branch = own_branch(actor) if workload else None
    repository = CatalogRepository(session)
    for name in missing:
        namespace, created = repository.get_or_create_namespace(
            name=name, created_by_workload_uid=actor.user_uid if workload else None)
        found[name] = namespace
        if created and branch is not None:
            grants.set_owning_branch(namespace_uid=namespace.uid, branch_uid=branch,
                                     granted_by_user_uid=actor.user_uid)
        elif created:
            grants.set_namespace_grant(
                namespace_uid=namespace.uid, principal_kind="user", principal_uid=actor.user_uid,
                role="editor" if workload else "owner", granted_by_user_uid=actor.user_uid, source="creator")
    return actor, [found[name] for name in names]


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
        current = allowing(actor, lambda candidate: GrantRepository(session).may_access_table(
            table_uid=existing.uid, actor=candidate, action="tables.update"))
        if current is None:
            raise not_editable(session, existing, actor=actor,
                               requested_namespaces=declared_namespaces(payload.get("namespaces")))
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
        # Registering a table again never changes its namespaces: an application's
        # migration applies its declaration at finalization, and a table with no
        # migration changes only through an explicit request (ADR 0028).
        current_names = set(namespace_names(session, existing.uid))
        return CatalogRegistrationResult(
            table=existing, created=False, matched_by='physical_table_name',
            namespaces_not_applied=tuple(name for name in declared_namespaces(payload.get("namespaces"))
                                         if name not in current_names))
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
    repository = CatalogRepository(session)
    caller = str(actor.user_uid)
    names = declared_namespaces(payload.get("namespaces"))
    if names:
        actor, namespaces = admit_namespaces(session, actor, names)
    elif is_workload(actor):
        raise CatalogAccessError(
            "namespace_required",
            f"Workload {caller} creates tables only in a namespace where it holds tables.create. "
            "Set the table's namespace.",
            caller_user_uid=caller,
        )
    else:
        namespaces = []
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
        namespace_uids=tuple(namespace.uid for namespace in namespaces),
        description=payload.get("description"),
        migration_package=alembic.get("package"),
        migration_namespace=alembic.get("migration_namespace"),
        migration_provider_key=alembic.get("provider_key"),
        time_index=time_index_spec,
        created_by_user_uid=actor.user_uid,
    )
    table = repository.register_table(registration)
    table.protect_from_deletion = (
        table.protect_from_deletion
        or bool(payload.get("protect_from_deletion", False))
    )
    if not namespaces:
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

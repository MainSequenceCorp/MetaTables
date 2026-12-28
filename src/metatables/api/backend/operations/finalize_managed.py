"""Reconcile a managed catalog contract with PostgreSQL's observed table shape."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import inspect, or_, select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.operations.register_catalog import time_index_spec_from_contract
from metatables.api.backend.persistence.models import MetaTable, TimeIndexTable


def foreign_key_target_names(snapshot: Mapping[str, Any]) -> set[str]:
    """The physical table names a snapshot's foreign keys reference."""
    return {
        str(item.get("target_table_name") or "")
        for item in snapshot.get("constraints") or ()
        if isinstance(item, Mapping) and item.get("constraint_type") == "f"
    }


def renamed_keys(values: Mapping[str, Any], renames: Mapping[str, str]) -> dict[str, Any]:
    """``values`` keyed by column name, under the names ``renames`` (old -> new) gives them.

    A name a rename took over no longer holds what was kept under it; it was another column.
    """
    targets = set(renames.values())
    return {renames.get(name, name): value for name, value in values.items()
            if name in renames or name not in targets}


def rename_storage_layout(layout: Any, renames: Mapping[str, str]) -> Any:
    """A time-index storage layout, authored or normalized, under its columns' new names."""
    if not isinstance(layout, Mapping) or not renames:
        return layout

    def names(values: Any) -> Any:
        return [renames.get(name, name) for name in values] if isinstance(values, list) else values

    renamed = dict(layout)
    for key, field in (("time_index", "name"), ("index_progress", "grain"),
                       ("uniqueness", "columns"), ("tail_delete", "scope_dimensions")):
        if isinstance(renamed.get(key), Mapping) and field in renamed[key]:
            value = renamed[key][field]
            renamed[key] = {**renamed[key], field: renames.get(value, value)
                            if isinstance(value, str) else names(value)}
    if "identity_dimensions" in renamed:
        renamed["identity_dimensions"] = names(renamed["identity_dimensions"])
    if isinstance(renamed.get("secondary_indexes"), list):
        renamed["secondary_indexes"] = [
            {**index, "columns": names(index.get("columns"))} if isinstance(index, Mapping) else index
            for index in renamed["secondary_indexes"]]
    return renamed


def rename_time_index_profile(profile: Mapping[str, Any], renames: Mapping[str, str]) -> dict[str, Any]:
    """A time-index profile's time column, index columns and layout under their new names."""
    renamed = dict(profile)
    if isinstance(renamed.get("time_index_name"), str):
        renamed["time_index_name"] = renames.get(renamed["time_index_name"], renamed["time_index_name"])
    if isinstance(renamed.get("index_names"), (list, tuple)):
        renamed["index_names"] = [renames.get(name, name) for name in renamed["index_names"]]
    if renamed.get("storage_layout") is not None:
        renamed["storage_layout"] = rename_storage_layout(renamed["storage_layout"], renames)
    return renamed


def corrected_time_index_profile(
    contract: Mapping[str, Any], specialization: TimeIndexTable, declared: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``contract`` and the profile's changes once a stale profile names what a model declares.

    The stored statistics are keyed by the old columns' values, so none is kept. The
    partitioning stays as stored: a correction never makes the table a hypertable.
    """
    authoring = contract.get("authoring") or {}
    prior = authoring.get("time_indexed") or {}
    authored = {**{key: value for key, value in prior.items() if key != "storage_layout"}, **declared}
    corrected = {**contract, "authoring": {**authoring, "time_indexed": authored}}
    spec = time_index_spec_from_contract({}, corrected)
    layout = spec.normalized_layout()
    if partitioning := (specialization.storage_layout or {}).get("partitioning"):
        layout["partitioning"] = partitioning
    return corrected, {
        "time_index_name": spec.time_index_name,
        "index_names": list(spec.index_names),
        "storage_layout": layout,
        "index_stats": {},
    }


def contract_from_physical_snapshot(
    *, session: Session, table: MetaTable, snapshot: Mapping[str, Any],
    authored_metadata: Mapping[str, Any] | None = None,
    registered: Mapping[str, list[MetaTable]] | None = None,
    renamed_columns: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Use physical column, index, and FK facts; preserve declared semantic metadata.

    ``registered`` holds the DataSource's MetaTables by physical name, read once for
    a batch; without it each foreign key's target is read here. A column in
    ``renamed_columns`` (old -> new) keeps what the catalog holds about it under its new
    name, and so does the time-index profile that names it (ADR 0039).
    """
    renamed_columns = renamed_columns or {}
    schema = str(snapshot.get("schema_name") or table.physical_schema or "").strip()
    name = str(snapshot.get("table_name") or table.physical_table_name or "").strip()
    if name != table.physical_table_name or (table.physical_schema and schema != table.physical_schema):
        raise CatalogInvariantError("Physical introspection did not match the reserved binding")
    constraints = [item for item in snapshot.get("constraints") or () if isinstance(item, Mapping)]
    primary = {
        str(column)
        for item in constraints if item.get("constraint_type") == "p"
        for column in item.get("source_columns") or ()
    }
    unique = {
        str((item.get("source_columns") or ())[0])
        for item in constraints
        if item.get("constraint_type") == "u" and len(item.get("source_columns") or ()) == 1
    }
    existing = table.table_contract if isinstance(table.table_contract, dict) else {}
    prior_columns = renamed_keys({
        item.get("name"): item for item in existing.get("columns") or ()
        if isinstance(item, Mapping)
    }, renamed_columns)
    authored_columns = {column["name"]: column for column in
                        (authored_metadata or {}).get("columns") or ()}
    columns = []
    for index, item in enumerate(snapshot.get("columns") or ()):
        if not isinstance(item, Mapping) or not item.get("name"):
            continue
        column_name = str(item["name"])
        prior = prior_columns.get(column_name) or {}
        # Match registration semantics: absent/empty metadata preserves the
        # catalog's descriptions. Authored shape never overrides fresh DDL.
        authored = authored_columns.get(column_name, {})
        prior = {**prior, **{key: value for key, value in authored.items()
                            if key in {"description", "label", "logical_name"} and value}}
        # The application's model decides whether a column is encrypted (ADR 0025); an
        # authored entry without the key keeps the catalog's answer.
        encryption = authored["encryption"] if "encryption" in authored else prior.get("encryption")
        columns.append({
            "name": column_name,
            "logical_name": prior.get("logical_name"),
            "data_type": prior.get("data_type") or item.get("data_type") or item.get("backend_type"),
            "backend_type": item.get("backend_type") or item.get("data_type"),
            "nullable": bool(item.get("nullable", True)),
            "primary_key": column_name in primary,
            "unique": column_name in unique,
            "ordinal_position": int(item.get("ordinal_position") or index),
            "description": prior.get("description"),
            "label": prior.get("label"),
            **({"encryption": encryption} if encryption else {}),
        })
    if not columns:
        raise CatalogInvariantError("Physical introspection returned no columns")
    indexes = []
    for item in snapshot.get("indexes") or ():
        if isinstance(item, Mapping):
            indexes.append({
                "name": item.get("name"),
                "columns": list(item.get("columns") or ()),
                "unique": bool(item.get("unique", False)),
                "method": item.get("method"),
                "expression": item.get("expression"),
            })
    foreign_keys = []
    for item in constraints:
        if item.get("constraint_type") != "f":
            continue
        target_schema = str(item.get("target_schema_name") or schema)
        target_name = str(item.get("target_table_name") or "")
        # A reserved row may store an empty schema while the DataSource's
        # default schema is only known after physical introspection.
        if registered is None:
            schema_predicate = MetaTable.physical_schema == target_schema
            if target_schema == schema:
                schema_predicate = or_(schema_predicate, MetaTable.physical_schema == "")
            targets = list(session.scalars(select(MetaTable).where(
                MetaTable.data_source_uid == table.data_source_uid,
                schema_predicate,
                MetaTable.physical_table_name == target_name,
            )))
        else:
            targets = [
                candidate for candidate in registered.get(target_name, ())
                if candidate.data_source_uid == table.data_source_uid
                and (candidate.physical_schema == target_schema
                     or target_schema == schema and candidate.physical_schema == "")
                and not inspect(candidate).was_deleted and candidate not in session.deleted
            ]
        if len(targets) != 1:
            raise CatalogInvariantError("Physical foreign-key target is not uniquely registered")
        target = targets[0]
        foreign_keys.append({
            "name": item.get("name"),
            "source_columns": list(item.get("source_columns") or ()),
            "target_meta_table_uid": str(target.uid),
            "target_columns": list(item.get("target_columns") or ()),
            "on_delete": item.get("on_delete") or "restrict",
        })
    authoring = existing.get("authoring")
    profile = authoring.get("time_indexed") if isinstance(authoring, Mapping) else None
    if isinstance(profile, Mapping) and renamed_columns:
        profile = rename_time_index_profile(profile, renamed_columns)
        existing = {**existing, "authoring": {**authoring, "time_indexed": profile}}
        authoring = existing["authoring"]
    if isinstance(profile, Mapping) and "cadence" in (authored_metadata or {}):
        # The contract's authored copy follows the declaration too; none drops the key (#131).
        profile = {key: value for key, value in profile.items() if key != "cadence"}
        if authored_metadata["cadence"]:
            profile["cadence"] = authored_metadata["cadence"]
        existing = {**existing, "authoring": {**authoring, "time_indexed": profile}}
    contract = {
        **existing,
        "physical": {"schema": schema, "table_name": name},
        "columns": columns,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }
    return normalize_table_contract(
        contract,
        management_mode="platform_managed",
        allow_platform_managed_physical_table_name=True,
    )

"""Reconcile a managed catalog contract with PostgreSQL's observed table shape."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from api.backend.contracts.table_contracts import normalize_table_contract
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.persistence.models import MetaTable


def contract_from_physical_snapshot(
    *, session: Session, table: MetaTable, snapshot: Mapping[str, Any]
) -> dict[str, Any]:
    """Use physical column, index, and FK facts; preserve declared semantic metadata."""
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
    prior_columns = {
        item.get("name"): item for item in existing.get("columns") or ()
        if isinstance(item, Mapping)
    }
    columns = []
    for index, item in enumerate(snapshot.get("columns") or ()):
        if not isinstance(item, Mapping) or not item.get("name"):
            continue
        column_name = str(item["name"])
        prior = prior_columns.get(column_name) or {}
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
        schema_predicate = MetaTable.physical_schema == target_schema
        if target_schema == schema:
            schema_predicate = or_(schema_predicate, MetaTable.physical_schema == "")
        targets = list(session.scalars(select(MetaTable).where(
            MetaTable.organization_uid == table.organization_uid,
            MetaTable.data_source_uid == table.data_source_uid,
            schema_predicate,
            MetaTable.physical_table_name == target_name,
        )))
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

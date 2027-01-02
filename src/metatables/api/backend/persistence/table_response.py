"""Batch projection of locally owned MetaTable response fields."""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.access_roles import role_actions
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    DataSource,
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
    MetaTableLabel,
    Namespace,
    TimeIndexTable,
)


def project_meta_tables(
    session: Session, *, rows: tuple[MetaTable, ...], actor: TrustedActorFacts, sources: dict | None = None
) -> list[dict]:
    """Hydrate one filtered page without issuing one query per table."""
    if not rows:
        return []
    uids = [table.uid for table in rows]
    namespaces = {
        item.uid: item.name
        for item in session.scalars(
            select(Namespace).where(Namespace.uid.in_([row.namespace_uid for row in rows if row.namespace_uid]))
        )
    }
    labels: dict[UUID, list[str]] = defaultdict(list)
    for table_uid, name in session.execute(
        select(MetaTableLabel.meta_table_uid, Label.name)
        .join(Label, Label.uid == MetaTableLabel.label_uid)
        .where(MetaTableLabel.meta_table_uid.in_(uids))
        .order_by(Label.name)
    ):
        labels[table_uid].append(name)
    columns: dict[UUID, list[dict]] = defaultdict(list)
    for column in session.scalars(
        select(MetaTableColumn)
        .where(MetaTableColumn.meta_table_uid.in_(uids))
        .order_by(MetaTableColumn.meta_table_uid, MetaTableColumn.ordinal_position)
    ):
        columns[column.meta_table_uid].append(
            {
                "name": column.name,
                "logical_name": column.logical_name,
                "data_type": column.data_type,
                "backend_type": column.backend_type,
                "nullable": column.nullable,
                "primary_key": column.primary_key,
                "unique": column.unique,
                "ordinal_position": column.ordinal_position,
                "description": column.description,
                "label": column.label,
                "encryption": (column.contract_fragment or {}).get("encryption"),
                "contract_fragment": column.contract_fragment,
            }
        )
    indexes: dict[UUID, list[dict]] = defaultdict(list)
    for index in session.scalars(select(MetaTableIndex).where(MetaTableIndex.meta_table_uid.in_(uids))):
        indexes[index.meta_table_uid].append(
            {
                "name": index.name,
                "columns": index.columns,
                "unique": index.unique,
                "method": index.method,
                "expression": index.expression,
                "contract_fragment": index.contract_fragment,
            }
        )
    time_tables = {
        item.meta_table_uid: item
        for item in session.scalars(select(TimeIndexTable).where(TimeIndexTable.meta_table_uid.in_(uids)))
    }
    page_foreign_keys = tuple(
        session.scalars(
            select(MetaTableForeignKey).where(
                (MetaTableForeignKey.source_table_uid.in_(uids))
                | (MetaTableForeignKey.target_table_uid.in_(uids))
            )
        )
    )
    candidate_uids = set(uids)
    for foreign_key in page_foreign_keys:
        candidate_uids.update((foreign_key.source_table_uid, foreign_key.target_table_uid))
    # Check only referenced endpoints; a page must not load every table grant.
    visible_uid_set = set(
        session.scalars(
            select(MetaTable.uid).where(
                MetaTable.uid.in_(candidate_uids),
                GrantRepository.table_access_predicate(actor),
            )
        )
    )
    related_uids = set()
    foreign_keys: dict[UUID, list[MetaTableForeignKey]] = defaultdict(list)
    incoming: dict[UUID, list[MetaTableForeignKey]] = defaultdict(list)
    for foreign_key in page_foreign_keys:
        if foreign_key.source_table_uid not in visible_uid_set or foreign_key.target_table_uid not in visible_uid_set:
            continue
        foreign_keys[foreign_key.source_table_uid].append(foreign_key)
        incoming[foreign_key.target_table_uid].append(foreign_key)
        related_uids.update((foreign_key.source_table_uid, foreign_key.target_table_uid))
    related = {
        table.uid: table
        for table in session.scalars(select(MetaTable).where(MetaTable.uid.in_(related_uids)))
    }

    def foreign_key_payload(foreign_key: MetaTableForeignKey) -> dict:
        target = related[foreign_key.target_table_uid]
        return {
            "name": foreign_key.name,
            "source_columns": foreign_key.source_columns,
            "target_table_uid": str(target.uid),
            "target_table_physical_table_name": target.physical_table_name,
            "target_table_physical_schema": target.physical_schema,
            "target_columns": foreign_key.target_columns,
            "on_delete": foreign_key.on_delete,
            "contract_fragment": foreign_key.contract_fragment,
        }

    roles = GrantRepository(session).table_roles(table_uids=uids, actor=actor)
    sources = sources or {}
    # Always given: a client needs the engine to know which namespace's table this is (ADR 0042).
    engines = {uid: engine for uid, engine in session.execute(
        select(DataSource.uid, DataSource.class_type)
        .where(DataSource.uid.in_({table.data_source_uid for table in rows})))}
    result = []
    for table in rows:
        schema_management: dict = {"mode": table.schema_management_mode}
        if table.schema_management_mode == "alembic_managed":
            schema_management["alembic"] = {
                "package": table.migration_package,
                "migration_namespace": table.migration_namespace,
                "provider_key": table.migration_provider_key,
                "alembic_version_meta_table_uid": (
                    str(table.alembic_version_meta_table_uid)
                    if table.alembic_version_meta_table_uid else None
                ),
                "revision": table.alembic_revision,
            }
        item = {
            "uid": str(table.uid),
            "role": roles.get(table.uid),
            "allowed_actions": list(role_actions("table", roles[table.uid])) if roles.get(table.uid) else [],
            "data_source": {
                "uid": str(table.data_source_uid),
                "data_source_uid": str(table.data_source_uid),
                "class_type": engines.get(table.data_source_uid),
            },
            "data_source_uid": str(table.data_source_uid),
            "identifier": table.identifier,
            "namespace": namespaces.get(table.namespace_uid),
            "namespace_uid": str(table.namespace_uid) if table.namespace_uid else None,
            "description": table.description,
            "concept_name": table.concept_name,
            "example_queries": table.example_queries or [],
            "labels": labels[table.uid],
            "management_mode": table.management_mode,
            "schema_management_mode": table.schema_management_mode,
            "schema_management": schema_management,
            "migration_package": table.migration_package,
            "migration_namespace": table.migration_namespace,
            "migration_provider_key": table.migration_provider_key,
            "alembic_version_meta_table_uid": (
                str(table.alembic_version_meta_table_uid)
                if table.alembic_version_meta_table_uid else None
            ),
            "alembic_revision": table.alembic_revision,
            "provisioning_status": table.provisioning_status,
            "table_kind": "time_indexed" if table.kind == "time_index" else "relational",
            "time_indexed": table.kind == "time_index",
            "physical_schema": table.physical_schema,
            "physical_table_name": table.physical_table_name,
            "table_contract": table.table_contract,
            "relation_kind": table.table_contract.get("physical", {}).get("relation_kind", "table"),
            "contract_version": table.contract_version,
            "introspection_snapshot": table.introspection_snapshot,
            "protect_from_deletion": table.protect_from_deletion,
            "columns": columns[table.uid],
            "indexes_meta": indexes[table.uid],
            "foreign_keys": [foreign_key_payload(key) for key in foreign_keys[table.uid]],
            "incoming_fks": [foreign_key_payload(key) for key in incoming[table.uid]],
            "creation_date": table.created_at,
        }
        source = sources.get(table.data_source_uid)
        if source is not None:
            item['data_source'].update(
                class_type=source.class_type, status=source.status,
                storage_access_mode=source.storage_access_mode,
                display_name=getattr(source, 'display_name', None),
            )
            item["capabilities"] = {
                "timescale_policies": source.class_type == "timescale_db"
                and table.kind == "time_index"
                and table.management_mode != "external_registered",
            }
        time_table = time_tables.get(table.uid)
        if time_table is not None:
            item.update(
                cadence=time_table.cadence,
                time_indexed_profile={
                    "time_index_meta_table_uid": str(table.uid),
                    "time_index_name": time_table.time_index_name,
                    "index_names": time_table.index_names,
                    "cadence": time_table.cadence,
                    "storage_layout": time_table.storage_layout,
                    "columns": columns[table.uid],
                },
            )
        result.append(item)
    return result

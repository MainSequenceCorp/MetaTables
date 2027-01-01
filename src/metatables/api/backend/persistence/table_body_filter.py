"""Catalog-only implementation of MetaTable body-filter predicates.

This is deliberately independent of HTTP and response serialization. Every
query begins with the local object-grant predicate before counting or paging.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    DataSource,
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableLabel,
    Namespace,
)
from metatables.api.backend.persistence.table_queries import TablePage
from metatables.contracts.namespaces import SQLITE_SEPARATOR

LIST_FIELDS = {
    "identifiers": MetaTable.identifier,
    "identifier__in": MetaTable.identifier,
    "uids": MetaTable.uid,
    "uid__in": MetaTable.uid,
    "physical_schemas": MetaTable.physical_schema,
    "physical_schema__in": MetaTable.physical_schema,
    "physical_table_names": MetaTable.physical_table_name,
    "physical_table_name__in": MetaTable.physical_table_name,
    "data_source_uids": MetaTable.data_source_uid,
    "data_source__uid__in": MetaTable.data_source_uid,
    "data_source_uid__in": MetaTable.data_source_uid,

    "namespace_uids": MetaTable.namespace_uid,
    "namespace_uid__in": MetaTable.namespace_uid,
    "management_modes": MetaTable.management_mode,
    "management_mode__in": MetaTable.management_mode,
    "provisioning_statuses": MetaTable.provisioning_status,
    "provisioning_status__in": MetaTable.provisioning_status,
    "schema_management_modes": MetaTable.schema_management_mode,
    "schema_management_mode__in": MetaTable.schema_management_mode,
    "migration_provider_keys": MetaTable.migration_provider_key,
    "migration_provider_key__in": MetaTable.migration_provider_key,
}
EXACT_FIELDS = {
    "identifier": MetaTable.identifier,
    "uid": MetaTable.uid,
    "physical_schema": MetaTable.physical_schema,
    "physical_table_name": MetaTable.physical_table_name,
    "data_source__uid": MetaTable.data_source_uid,
    "data_source_uid": MetaTable.data_source_uid,

    "namespace_uid": MetaTable.namespace_uid,
    "management_mode": MetaTable.management_mode,
    "provisioning_status": MetaTable.provisioning_status,
    "schema_management_mode": MetaTable.schema_management_mode,
    "migration_provider_key": MetaTable.migration_provider_key,
}
CONTAINS_FIELDS = {
    "identifier__contains": MetaTable.identifier,
    "physical_schema__contains": MetaTable.physical_schema,
    "physical_table_name__contains": MetaTable.physical_table_name,
    "migration_provider_key__contains": MetaTable.migration_provider_key,
}
NAMESPACE_LIST_FIELDS = {"namespaces", "namespace__in"}
NAMESPACE_EXACT_FIELDS = {"namespace"}
NAMESPACE_CONTAINS_FIELDS = {"namespace__contains"}
LABEL_FIELDS = {"labels", "labels__in", "labels__contains"}
SPECIAL_FIELDS = {

    "namespace__isnull",
    "namespace__empty",
    "time_indexed",
    "q",
}
CONTROL_FIELDS = {"ordering", "limit", "offset"}
FILTER_FIELDS = (
    set(LIST_FIELDS)
    | set(EXACT_FIELDS)
    | set(CONTAINS_FIELDS)
    | NAMESPACE_LIST_FIELDS
    | NAMESPACE_EXACT_FIELDS
    | NAMESPACE_CONTAINS_FIELDS
    | LABEL_FIELDS
    | SPECIAL_FIELDS
)
ORDER_FIELDS = {
    "uid": MetaTable.uid,
    "creation_date": MetaTable.created_at,
    "identifier": MetaTable.identifier,
    "physical_schema": MetaTable.physical_schema,
    "physical_table_name": MetaTable.physical_table_name,
    "management_mode": MetaTable.management_mode,
}
UUID_FIELDS = {
    "uid", "uid__in", "uids",
    "data_source__uid", "data_source_uid", "data_source__uid__in",
    "data_source_uid__in", "data_source_uids",

    "namespace_uid", "namespace_uid__in", "namespace_uids",
}


def _uuid(value: Any) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CatalogInvariantError("Invalid UID filter") from exc


def _nonempty_list(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list) or not value:
        raise CatalogInvariantError(f"{field} must be a nonempty list")
    return value


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise CatalogInvariantError(f"{field} must be a nonempty string")
    return value


def _bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise CatalogInvariantError(f"{field} must be a boolean")
    return value


def _label_match(*conditions):
    return exists(
        select(MetaTableLabel.uid)
        .join(Label, Label.uid == MetaTableLabel.label_uid)
        .where(
            MetaTableLabel.meta_table_uid == MetaTable.uid,
            *conditions,
        )
    )


def _namespace_match(*conditions):
    return exists(
        select(Namespace.uid).where(
            Namespace.uid == MetaTable.namespace_uid,
            *conditions,
        )
    )


def _named(session: Session, column, names: list[Any]):
    """Tables with one of these names. SQLite stores ``ledger.account`` as ``ledger__account``,
    and either finds it there, so that code finds its tables as it does on other engines."""
    stored = column.in_(names)
    if column is not MetaTable.physical_table_name or session.get_bind().dialect.name != "sqlite":
        return stored
    prefix = Namespace.name + SQLITE_SEPARATOR
    bare = func.substr(column, func.length(prefix) + 1)
    return or_(stored, and_(
        MetaTable.data_source_uid.in_(select(DataSource.uid).where(DataSource.class_type == "sqlite")),
        _namespace_match(column == prefix + bare, bare.in_(names))))


def _visible_criteria(
    session: Session,
    actor: TrustedActorFacts,
    filters: Mapping[str, Any],
    column_q: str | None = None,
) -> list:
    if not isinstance(filters, Mapping):
        raise CatalogInvariantError("Filters must be an object")
    unknown = set(filters) - FILTER_FIELDS - CONTROL_FIELDS
    if unknown:
        raise CatalogInvariantError(f"Unknown body filters: {', '.join(sorted(unknown))}")
    criteria = [GrantRepository.table_access_predicate(actor)]
    if column_q is not None:
        term = _text(column_q, "q").strip().lower()
        if not term:
            raise CatalogInvariantError("q is required")
        criteria.append(
            exists(
                select(MetaTableColumn.uid).where(
                    MetaTableColumn.meta_table_uid == MetaTable.uid,
                    or_(
                        func.lower(MetaTableColumn.name).contains(term, autoescape=True),
                        func.lower(MetaTableColumn.label).contains(term, autoescape=True),
                        func.lower(MetaTableColumn.description).contains(term, autoescape=True),
                    ),
                )
            )
        )

    for name, column in LIST_FIELDS.items():
        if name in filters:
            values = _nonempty_list(filters[name], name)
            selected = [_uuid(value) for value in values] if name in UUID_FIELDS else values
            criteria.append(_named(session, column, selected))
    for name, column in EXACT_FIELDS.items():
        if name in filters:
            value = filters[name]
            criteria.append(_named(session, column, [value]) if name == "physical_table_name"
                            else column == (_uuid(value) if name in UUID_FIELDS else value))
    for name, column in CONTAINS_FIELDS.items():
        if name in filters:
            criteria.append(column.contains(_text(filters[name], name), autoescape=True))

    for name in NAMESPACE_LIST_FIELDS:
        if name in filters:
            values = _nonempty_list(filters[name], name)
            criteria.append(_namespace_match(Namespace.name.in_(values)))
    if "namespace" in filters:
        name = _text(filters["namespace"], "namespace")
        criteria.append(_namespace_match(Namespace.name == name))
    if "namespace__contains" in filters:
        name = _text(filters["namespace__contains"], "namespace__contains")
        criteria.append(_namespace_match(Namespace.name.contains(name, autoescape=True)))
    for name in ("namespace__isnull", "namespace__empty"):
        if name in filters:
            is_empty = _bool(filters[name], name)
            criterion = (
                MetaTable.namespace_uid.is_(None)
                if is_empty
                else MetaTable.namespace_uid.is_not(None)
            )
            criteria.append(criterion)

    if "time_indexed" in filters:
        indexed = _bool(filters["time_indexed"], "time_indexed")
        criteria.append(MetaTable.kind == ("time_index" if indexed else "relational"))

    if "labels__in" in filters:
        names = [
            _text(name, "labels__in")
            for name in _nonempty_list(filters["labels__in"], "labels__in")
        ]
        criteria.append(_label_match(Label.name.in_(names)))
    if "labels__contains" in filters:
        value = _text(filters["labels__contains"], "labels__contains")
        criteria.append(
            _label_match(
                func.lower(Label.name).contains(value.lower(), autoescape=True),
            )
        )
    if "labels" in filters:
        tokens = [
            part.strip()
            for part in _text(filters["labels"], "labels").split(",")
            if part.strip()
        ]
        if tokens:
            try:
                uids = [UUID(token) for token in tokens]
            except ValueError:
                criteria.append(_label_match(Label.name.in_(tokens)))
            else:
                criteria.append(_label_match(Label.uid.in_(uids)))
    if "q" in filters:
        value = _text(filters["q"], "q").strip()
        if value:
            pattern = value.lower()
            criteria.append(
                or_(
                    func.lower(MetaTable.identifier).contains(pattern, autoescape=True),
                    func.lower(MetaTable.physical_table_name).contains(pattern, autoescape=True),
                )
            )
    return criteria


def visible_table_uids(
    session: Session,
    *,
    actor: TrustedActorFacts,
    filters: Mapping[str, Any],
) -> list[UUID]:
    """Every table UID the caller may read that matches the filters, without paging."""
    return list(session.scalars(select(MetaTable.uid).where(*_visible_criteria(session, actor, filters))))


def filter_visible_tables(
    session: Session,
    *,
    actor: TrustedActorFacts,
    filters: Mapping[str, Any],
    column_q: str | None = None,
) -> TablePage:
    """Apply all source body-filter aliases to locally visible tables.

    Historic numeric label IDs have no meaning in the independent catalog.
    DataSource and other external-object hydration belongs to the API layer.
    """
    criteria = _visible_criteria(session, actor, filters, column_q)
    limit = filters.get("limit", 5000)
    offset = filters.get("offset", 0)
    if type(limit) is not int or not 1 <= limit <= 5000:
        raise CatalogInvariantError("limit must be an integer between 1 and 5000")
    if type(offset) is not int or offset < 0:
        raise CatalogInvariantError("offset must be a nonnegative integer")
    ordering = filters.get("ordering", ["physical_schema", "physical_table_name"])
    if (
        not isinstance(ordering, list)
        or not ordering
        or any(not isinstance(item, str) for item in ordering)
    ):
        raise CatalogInvariantError("ordering must be a nonempty list of fields")
    invalid = [item for item in ordering if item.lstrip("-") not in ORDER_FIELDS]
    if invalid:
        raise CatalogInvariantError(f"Invalid ordering fields: {invalid}")
    sort = [
        ORDER_FIELDS[item.lstrip("-")].desc()
        if item.startswith("-")
        else ORDER_FIELDS[item].asc()
        for item in ordering
    ]
    count = session.scalar(select(func.count()).select_from(MetaTable).where(*criteria)) or 0
    rows = tuple(
        session.scalars(
            select(MetaTable)
            .where(*criteria)
            .order_by(*sort, MetaTable.uid)
            .limit(limit)
            .offset(offset)
        )
    )
    return TablePage(count=count, results=rows)

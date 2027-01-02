"""A namespace is a database schema: its name, and what a table of it is called (ADR 0042).

Shared by the client and the API, so that both read a declared name the same way.
"""

from __future__ import annotations

import re

NAMESPACE_MAX_LENGTH = 63
# SQLite has no schemas: there ``ledger.account`` is stored as ``ledger__account``. A
# namespace never contains this, so the stored name can be read in only one way.
SQLITE_SEPARATOR = "__"
# Schemas that an engine, or MetaTables, uses itself. They are reserved on every engine, so a
# namespace that works locally also works when hosted.
RESERVED_NAMESPACES = frozenset({
    "public", "dbo", "metatables", "auto_ontology", "information_schema", "sys", "guest", "mysql",
    "performance_schema", "main", "temp",
})
RESERVED_NAMESPACE_PREFIXES = ("pg_", "db_", "sqlite_", "timescaledb_", "_timescaledb_")
# What the client and the catalog write for "no namespace", on any engine.
DEFAULT_SCHEMAS = frozenset({"", "public", "main"})


class NamespaceNameError(ValueError):
    """A name that cannot be a schema on every engine."""


def namespace_name(value: object) -> str:
    """The namespace a declared name means: ``ERP-base`` is ``erp_base``.

    Every character that is not a letter or a digit becomes an underscore, and runs of
    underscores become one. A name that is then empty, reserved, too long, or starts with a
    digit is refused.
    """
    declared = str(value or "").strip()
    name = re.sub(r"[^0-9a-z]+", "_", declared.lower()).rstrip("_")
    if not name:
        raise NamespaceNameError(f"Namespace {declared!r} needs at least one letter or digit.")
    if name[0].isdigit():
        raise NamespaceNameError(f"Namespace {declared!r} cannot start with a digit.")
    if len(name) > NAMESPACE_MAX_LENGTH:
        raise NamespaceNameError(
            f"Namespace {declared!r} has more than {NAMESPACE_MAX_LENGTH} characters.")
    if name in RESERVED_NAMESPACES or name.startswith(RESERVED_NAMESPACE_PREFIXES):
        raise NamespaceNameError(
            f"Namespace {declared!r} is reserved: a database engine or MetaTables uses {name!r} itself.")
    return name


def is_default_schema(schema: str | None) -> bool:
    return schema is None or schema in DEFAULT_SCHEMAS


def sqlite_table_name(schema: str | None, table: str) -> str:
    """What a table is called in SQLite's one file."""
    return table if is_default_schema(schema) else f"{schema}{SQLITE_SEPARATOR}{table}"


def split_sqlite_table_name(name: str) -> tuple[str | None, str]:
    """The namespace and table a stored SQLite name is read as."""
    schema, separator, table = name.partition(SQLITE_SEPARATOR)
    if not (separator and schema and table):
        return None, name
    return schema, table


def declared_relation(schema: str | None, table: str, *, namespace: str | None, sqlite: bool) -> tuple[str, str]:
    """A catalog row's schema and table as a model declares them.

    On SQLite the row names ``ledger__account`` in the file's one schema. That is read back
    there only: on other engines it is a table that really has that name.
    """
    if sqlite and namespace and is_default_schema(schema) and table.startswith(namespace + SQLITE_SEPARATOR):
        return namespace, table[len(namespace + SQLITE_SEPARATOR):]
    return schema or "public", table


def relation_filters(relations) -> dict[str, list[str]]:
    """Catalog filters that find the tables ``(schema, name)`` on any engine.

    They name each table both ways it can be stored, so they also find others: compare the
    rows they return by their ``relation``.
    """
    relations = list(relations)
    schemas = [schema or "public" for schema, _table in relations]
    names = [table for _schema, table in relations]
    flat = [sqlite_table_name(schema, table) for schema, table in relations if not is_default_schema(schema)]
    return {"physical_schema__in": list(dict.fromkeys([*schemas, *(["public"] if flat else [])])),
            "physical_table_name__in": list(dict.fromkeys([*names, *flat]))}


def qualified_name(schema: str | None, table: str) -> str:
    """``ledger.account``, or ``account`` for a table without a namespace."""
    return table if is_default_schema(schema) else f"{schema}.{table}"


__all__ = [
    "DEFAULT_SCHEMAS",
    "NAMESPACE_MAX_LENGTH",
    "NamespaceNameError",
    "RESERVED_NAMESPACES",
    "RESERVED_NAMESPACE_PREFIXES",
    "SQLITE_SEPARATOR",
    "declared_relation",
    "is_default_schema",
    "namespace_name",
    "qualified_name",
    "relation_filters",
    "split_sqlite_table_name",
    "sqlite_table_name",
]

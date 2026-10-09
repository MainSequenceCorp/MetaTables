"""Read a PostgreSQL table shape for an authorized catalog binding."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from psycopg2.extras import RealDictCursor

from metatables.api.backend.backends.adapters.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from metatables.api.backend.backends.adapters.sqlite_connection import configure_cursor
from metatables.api.backend.backends.contracts import PhysicalIntrospectionError
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource

# pg_class and pg_attribute are readable whatever the login's privileges, unlike
# information_schema, which hides what the login can't access (MetaTables #51).
# The relation kinds match those information_schema.columns describes.
_RELATION_SQL = """
    SELECT c.relname AS _binding_table, (SELECT count(*) FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) AS column_count,
           pg_has_role(current_user, c.relowner, 'MEMBER') AS owner_reachable
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = %s AND c.relname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'f')
"""
_OTHER_SCHEMAS_SQL = """
    SELECT c.relname AS _binding_table, n.nspname
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relname = ANY(%s) AND n.nspname <> %s AND c.relkind IN ('r', 'p', 'v', 'f')
     ORDER BY n.nspname
"""
_PROVIDER_STORAGE_SQL = """
    SELECT n.nspname AS schema_name, c.relname AS table_name,
           pg_get_userbyid(c.relowner) AS owner,
           pg_has_role(current_user, c.relowner, 'MEMBER') AS owner_reachable
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind IN ('r', 'p') AND c.relname = ANY(%s)
     ORDER BY n.nspname, c.relname
"""
_COLUMNS_SQL = """
    SELECT table_name AS _binding_table, column_name AS name, data_type, udt_name AS backend_type,
           is_nullable = 'YES' AS nullable, ordinal_position
      FROM information_schema.columns
     WHERE table_schema = %s AND table_name = ANY(%s)
     ORDER BY ordinal_position
"""
_INDEXES_SQL = """
    SELECT rel.relname AS _binding_table, idx.relname AS name,
           pg_get_indexdef(idx.oid) AS definition,
           ix.indisunique AS unique,
           am.amname AS method,
           pg_get_expr(ix.indexprs, ix.indrelid) AS expression,
           ARRAY(
               SELECT att.attname
                 FROM unnest(ix.indkey) WITH ORDINALITY AS key(attnum, position)
                 JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = key.attnum
                ORDER BY key.position
           ) AS columns
      FROM pg_index ix
      JOIN pg_class rel ON rel.oid = ix.indrelid
      JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
      JOIN pg_class idx ON idx.oid = ix.indexrelid
      JOIN pg_am am ON am.oid = idx.relam
     WHERE nsp.nspname = %s AND rel.relname = ANY(%s)
     ORDER BY idx.relname
"""
_CONSTRAINTS_SQL = """
    SELECT rel.relname AS _binding_table, con.conname AS name,
           con.contype AS constraint_type,
           pg_get_constraintdef(con.oid, true) AS definition,
           ARRAY(
               SELECT att.attname
                 FROM unnest(con.conkey) WITH ORDINALITY AS key(attnum, position)
                 JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = key.attnum
                ORDER BY key.position
           ) AS source_columns,
           target_nsp.nspname AS target_schema_name,
           target_rel.relname AS target_table_name,
           ARRAY(
               SELECT att.attname
                 FROM unnest(con.confkey) WITH ORDINALITY AS key(attnum, position)
                 JOIN pg_attribute att ON att.attrelid = target_rel.oid AND att.attnum = key.attnum
                ORDER BY key.position
           ) AS target_columns,
           CASE con.confdeltype
               WHEN 'a' THEN 'no action'
               WHEN 'r' THEN 'restrict'
               WHEN 'c' THEN 'cascade'
               WHEN 'n' THEN 'set null'
               WHEN 'd' THEN 'set default'
           END AS on_delete
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
      JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
      LEFT JOIN pg_class target_rel ON target_rel.oid = con.confrelid
      LEFT JOIN pg_namespace target_nsp ON target_nsp.oid = target_rel.relnamespace
     WHERE nsp.nspname = %s AND rel.relname = ANY(%s)
     ORDER BY con.conname
"""


def introspect_postgresql_table(
    *, source: RuntimeDataSource, physical_schema: str | None, physical_table_name: str
) -> dict[str, Any]:
    result = introspect_postgresql_tables(
        source=source, physical_tables=[(physical_schema, physical_table_name)]
    )[(physical_schema, physical_table_name)]
    if isinstance(result, PhysicalIntrospectionError):
        raise result
    return result


def _by_table(cursor):
    rows = defaultdict(list)
    for row in cursor.fetchall():
        item = dict(row)
        rows[item.pop("_binding_table")].append(item)
    return rows


def introspect_postgresql_tables(*, source: RuntimeDataSource, physical_tables):
    """Four catalog queries per schema, sharing one read connection for the batch."""
    if source.class_type == "sqlite":
        from metatables.api.backend.backends.adapters.sqlite_introspection import (
            introspect_sqlite_tables,
        )
        return introspect_sqlite_tables(source=source, physical_tables=physical_tables)
    groups = defaultdict(dict)
    results = {}
    for original in physical_tables:
        physical_schema, name = original
        schema = physical_schema or source.connection.default_schema
        if any(not isinstance(value, str) or not value or "\x00" in value for value in (schema, name)):
            results[original] = PhysicalIntrospectionError("invalid_physical_identity")
        else:
            groups[schema][original] = name
    if not groups:
        return results
    with open_postgresql_connection(
        source, access="read", operation="meta_table_introspection"
    ) as connection:
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=True, statement_timeout_ms=15000)
                for schema, bindings in groups.items():
                    names = list(dict.fromkeys(bindings.values()))
                    cursor.execute(_RELATION_SQL, (schema, names))
                    relations = _by_table(cursor)
                    missing = [name for name in names if name not in relations]
                    other_schemas = {}
                    if missing:
                        cursor.execute(_OTHER_SCHEMAS_SQL, (missing, schema))
                        other_schemas = _by_table(cursor)
                    present = [name for name in names if name in relations]
                    shape = {}
                    if present:
                        for kind, sql in (("columns", _COLUMNS_SQL), ("indexes", _INDEXES_SQL),
                                          ("constraints", _CONSTRAINTS_SQL)):
                            cursor.execute(sql, (schema, present))
                            shape[kind] = _by_table(cursor)
                    for original, name in bindings.items():
                        if name not in relations:
                            results[original] = PhysicalIntrospectionError(
                                "physical_table_not_found",
                                other_schemas=[row["nspname"] for row in other_schemas.get(name, [])],
                            )
                            continue
                        relation = relations[name][0]
                        columns = shape["columns"][name]
                        # pg_catalog sees all columns; information_schema may hide
                        # some. Never reconcile a partial shape (MetaTables #51).
                        if len(columns) < relation["column_count"]:
                            results[original] = PhysicalIntrospectionError("physical_table_inaccessible")
                            continue
                        results[original] = {
                            "dialect": "postgresql", "schema_name": schema, "table_name": name,
                            "columns": columns, "indexes": shape["indexes"][name],
                            "constraints": shape["constraints"][name],
                            "owner_reachable": relation["owner_reachable"],
                        }
            connection.rollback()
        except DATABASE_ERRORS as exc:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIntrospectionError("physical_table_introspection_failed") from exc
    return results


def postgresql_provider_storage(
    *, source: RuntimeDataSource, table_names: list[str]
) -> list[dict[str, Any]]:
    """Every schema in which the provider's table names exist, with their owners."""
    with open_postgresql_connection(
        source, access="read", operation="migration_preflight"
    ) as connection:
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=True, statement_timeout_ms=15000)
                cursor.execute(_PROVIDER_STORAGE_SQL, (list(table_names),))
                rows = [dict(row) for row in cursor.fetchall()]
            connection.rollback()
        except DATABASE_ERRORS as exc:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIntrospectionError("physical_table_introspection_failed") from exc
    return rows

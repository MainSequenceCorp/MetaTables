"""Read a PostgreSQL table shape for an authorized catalog binding."""

from __future__ import annotations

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
    SELECT (SELECT count(*) FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) AS column_count,
           pg_has_role(current_user, c.relowner, 'MEMBER') AS owner_reachable
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p', 'v', 'f')
"""
_OTHER_SCHEMAS_SQL = """
    SELECT n.nspname
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relname = %s AND n.nspname <> %s AND c.relkind IN ('r', 'p', 'v', 'f')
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
    SELECT column_name AS name, data_type, udt_name AS backend_type,
           is_nullable = 'YES' AS nullable, ordinal_position
      FROM information_schema.columns
     WHERE table_schema = %s AND table_name = %s
     ORDER BY ordinal_position
"""
_INDEXES_SQL = """
    SELECT idx.relname AS name,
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
     WHERE nsp.nspname = %s AND rel.relname = %s
     ORDER BY idx.relname
"""
_CONSTRAINTS_SQL = """
    SELECT con.conname AS name,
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
     WHERE nsp.nspname = %s AND rel.relname = %s
     ORDER BY con.conname
"""


def introspect_postgresql_table(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
) -> dict[str, Any]:
    """Return the catalog columns, indexes, and constraints shape."""
    if source.class_type == "sqlite":
        from metatables.api.backend.backends.adapters.sqlite_introspection import (
            introspect_sqlite_table,
        )
        return introspect_sqlite_table(source=source, physical_schema=physical_schema,
                                       physical_table_name=physical_table_name)
    schema = physical_schema or source.connection.default_schema
    if not isinstance(schema, str) or not schema or "\x00" in schema:
        raise PhysicalIntrospectionError("invalid_physical_identity")
    if (
        not isinstance(physical_table_name, str)
        or not physical_table_name
        or "\x00" in physical_table_name
    ):
        raise PhysicalIntrospectionError("invalid_physical_identity")
    with open_postgresql_connection(
        source, access="read", operation="meta_table_introspection"
    ) as connection:
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=True, statement_timeout_ms=15000)
                arguments = (schema, physical_table_name)
                cursor.execute(_RELATION_SQL, arguments)
                relation = cursor.fetchone()
                if relation is None:
                    cursor.execute(_OTHER_SCHEMAS_SQL, (physical_table_name, schema))
                    raise PhysicalIntrospectionError(
                        "physical_table_not_found",
                        other_schemas=[row["nspname"] for row in cursor.fetchall()],
                    )
                cursor.execute(_COLUMNS_SQL, arguments)
                columns = [dict(row) for row in cursor.fetchall()]
                # Fewer visible columns than the table has: never a contract (#51).
                if len(columns) < relation["column_count"]:
                    raise PhysicalIntrospectionError("physical_table_inaccessible")
                cursor.execute(_INDEXES_SQL, arguments)
                indexes = [dict(row) for row in cursor.fetchall()]
                cursor.execute(_CONSTRAINTS_SQL, arguments)
                constraints = [dict(row) for row in cursor.fetchall()]
            connection.rollback()
        except DATABASE_ERRORS as exc:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIntrospectionError("physical_table_introspection_failed") from exc
    return {
        "dialect": "postgresql",
        "schema_name": schema,
        "table_name": physical_table_name,
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
        "owner_reachable": relation["owner_reachable"],
    }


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

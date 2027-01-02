"""SQLite as MetaTables uses it: one file, where ``ledger.account`` is ``ledger__account`` (ADR 0042).

SQLite has no schemas in one file, and foreign keys do not cross attached files. So models
and revisions name a schema as they do on PostgreSQL, and this dialect alone puts it into the
table's name: in the SQL it compiles, and back out of it in what it reflects. Hand-written SQL
is never rewritten (ADR 0007).
"""

from __future__ import annotations

import re

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.base import (
    SQLiteCompiler,
    SQLiteDDLCompiler,
    SQLiteIdentifierPreparer,
)
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite

from metatables.contracts.namespaces import SQLITE_SEPARATOR, is_default_schema, sqlite_table_name

DRIVER = "sqlite+metatables"

# The compiler writes a schema and a table apart, as ``schema.table``. The preparer marks the
# schema, and the finished statement joins the two.
_OPEN, _CLOSE = "\ue000", "\ue001"
_MARKED = re.compile(rf'{_OPEN}([^{_CLOSE}]*){_CLOSE}\.("(?:[^"]|"")+"|[\w$]+)')


def _joined(sql, default):
    def name(match):
        schema, table = match[1], match[2]
        if not schema:
            return default + table
        bare = table[1:-1] if table.startswith('"') else table
        return f'{default}"{schema}{SQLITE_SEPARATOR}{bare}"'

    return _MARKED.sub(name, sql) if sql and _OPEN in sql else sql


class _JoinedNames:
    """A compiler whose finished statement names tables as the file does."""

    _default_schema = ""

    @property
    def string(self):
        return self.__dict__.get("string")

    @string.setter
    def string(self, value):
        self.__dict__["string"] = _joined(value, self._default_schema)


class _Preparer(SQLiteIdentifierPreparer):
    def quote_schema(self, schema, force=None):
        if schema == "temp":
            return super().quote_schema(schema)
        return f"{_OPEN}{'' if is_default_schema(schema) else str(schema).replace(chr(34), chr(34) * 2)}{_CLOSE}"


class _Compiler(_JoinedNames, SQLiteCompiler):
    # A temporary table of the same name never stands in for a stored one.
    _default_schema = "main."

    @_JoinedNames.string.setter
    def string(self, value):
        _JoinedNames.string.fset(self, value)
        # An insert of several rows finds its VALUES in the statement by this text.
        if many := self._insertmanyvalues:
            self._insertmanyvalues = many._replace(
                single_values_expr=_joined(many.single_values_expr, self._default_schema),
                insert_crud_params=[
                    (column, name, _joined(text, self._default_schema), *rest)
                    for column, name, text, *rest in many.insert_crud_params])


class _DDLCompiler(_JoinedNames, SQLiteDDLCompiler):
    def visit_foreign_key_constraint(self, constraint, **kw):
        # SQLite's own version leaves out a key to another schema, which would be another file.
        return super(SQLiteDDLCompiler, self).visit_foreign_key_constraint(constraint, **kw)

    def define_constraint_remote_table(self, constraint, table, preparer):
        return preparer.format_table(table)

    def visit_create_index(self, create, include_schema=False, include_table_schema=True, **kw):
        # An index is in its table's file, so only the table's name carries the schema.
        index = create.element
        where = index.dialect_options["sqlite"]["where"]
        columns = ", ".join(
            self.sql_compiler.process(expression, include_table=False, literal_binds=True)
            for expression in index.expressions)
        sql = (
            f"CREATE {'UNIQUE ' if index.unique else ''}INDEX "
            f"{'IF NOT EXISTS ' if create.if_not_exists else ''}"
            f"{self._prepared_index_name(index, include_schema=False)} "
            f"ON {self.preparer.format_table(index.table)} ({columns})")
        if where is not None:
            sql += " WHERE " + self.sql_compiler.process(where, include_table=False, literal_binds=True)
        return sql

    def visit_drop_index(self, drop, **kw):
        return (f"DROP INDEX {'IF EXISTS ' if drop.if_exists else ''}"
                f"{self._prepared_index_name(drop.element, include_schema=False)}")


def _of_the_file(method):
    """A reflection method that looks a schema's table up by its name in the file."""
    def reflect(self, connection, table_name, schema=None, **kw):
        if schema == "temp":
            return method(self, connection, table_name, schema, **kw)
        return method(self, connection, sqlite_table_name(schema, table_name), None, **kw)

    return reflect


class SQLiteNamespaces(SQLiteDialect_pysqlite):
    """``namespaces`` are the schemas whose tables this connection reads back as such.

    Any other table with ``__`` in its name is an ordinary table that is called that.
    """

    supports_statement_cache = True
    preparer = _Preparer
    statement_compiler = _Compiler
    ddl_compiler = _DDLCompiler

    def __init__(self, namespaces=(), **kwargs):
        super().__init__(**kwargs)
        self.namespaces = frozenset(name for name in namespaces if not is_default_schema(name))

    def _split(self, name):
        schema, separator, table = name.partition(SQLITE_SEPARATOR)
        return (schema, table) if separator and table and schema in self.namespaces else (None, name)

    def get_schema_names(self, connection, **kw):
        return ["main", *sorted(self.namespaces)]

    def _names(self, method, connection, schema, kw):
        names = method(connection, None if schema != "temp" else schema, **kw)
        if schema == "temp":
            return names
        wanted = None if is_default_schema(schema) else schema
        prefix = f"{wanted}{SQLITE_SEPARATOR}"
        if wanted is not None and wanted not in self.namespaces:
            return [name[len(prefix):] for name in names if name.startswith(prefix)]
        return [table for found, table in map(self._split, names) if found == wanted]

    def get_table_names(self, connection, schema=None, **kw):
        return self._names(super().get_table_names, connection, schema, kw)

    def get_view_names(self, connection, schema=None, **kw):
        return self._names(super().get_view_names, connection, schema, kw)

    def get_foreign_keys(self, connection, table_name, schema=None, **kw):
        keys = []
        # Copies: SQLAlchemy keeps the ones it returns and hands them out again.
        for key in super().get_foreign_keys(connection, sqlite_table_name(schema, table_name), None, **kw):
            schema, table = self._split(key["referred_table"])
            keys.append({**key, "referred_schema": schema, "referred_table": table})
        return keys

    has_table = _of_the_file(SQLiteDialect_pysqlite.has_table)
    get_columns = _of_the_file(SQLiteDialect_pysqlite.get_columns)
    get_pk_constraint = _of_the_file(SQLiteDialect_pysqlite.get_pk_constraint)
    get_indexes = _of_the_file(SQLiteDialect_pysqlite.get_indexes)
    get_unique_constraints = _of_the_file(SQLiteDialect_pysqlite.get_unique_constraints)
    get_check_constraints = _of_the_file(SQLiteDialect_pysqlite.get_check_constraints)
    get_table_options = _of_the_file(SQLiteDialect_pysqlite.get_table_options)
    get_view_definition = _of_the_file(SQLiteDialect_pysqlite.get_view_definition)


registry.register("sqlite.metatables", __name__, "SQLiteNamespaces")


def table_name(compiler, name, schema):
    """What Alembic writes for a table it renames or alters; its own version quotes the schema."""
    prefix = compiler.preparer.quote_schema(schema) + "." if schema else ""
    return prefix + compiler.preparer.quote(name)


__all__ = ["DRIVER", "SQLiteNamespaces", "table_name"]

"""SQLite DB-API adapter for the shared physical operations.

Only internal composable query fragments are compiled here. Caller SQL is
executed verbatim and must declare the SQLite dialect in compiled-sql.v1.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import namedtuple
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from psycopg2 import sql
from psycopg2.extras import Json

from metatables.api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    require_data_source_access,
)
from metatables.api.request_timing import commit_time


def normalize_schema(schema):
    if schema not in (None, "", "public"):
        raise DataSourceAdmissionError(
            "unsupported_sqlite_schema", "SQLite supports the default schema only.", status_code=409
        )
    return "main"


def render(statement):
    if isinstance(statement, sql.Composed):
        return "".join(render(part) for part in statement.seq)
    if isinstance(statement, sql.Identifier):
        parts = list(statement.strings)
        if len(parts) == 2:
            parts[0] = normalize_schema(parts[0])
        return ".".join('"' + part.replace('"', '""') + '"' for part in parts)
    if isinstance(statement, sql.Placeholder):
        return ":" + statement.name if statement.name else "?"
    if isinstance(statement, sql.SQL):
        return statement.string.replace("%s", "?")
    raise TypeError("Unsupported internal SQL fragment")


def bind_value(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("SQLite timestamps require an explicit UTC offset.")
        return (
            value.astimezone(timezone.utc)
            .replace(tzinfo=None)
            .isoformat(" ", timespec="microseconds")
        )
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return value.hex
    if isinstance(value, Json):
        return json.dumps(value.adapted, separators=(",", ":"), allow_nan=False)
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), allow_nan=False)
    if isinstance(value, Decimal):
        # SQLite stores NUMERIC as INTEGER or REAL; keep integral values exact.
        if value == value.to_integral_value() and -(2**63) <= value < 2**63:
            return int(value)
        return float(value)
    return value


def _datetime(raw):
    value = datetime.fromisoformat(raw.decode())
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


class SQLiteCursor:
    def __init__(self, connection, *, dictionaries=False):
        self.connection = connection
        self.raw = connection.raw.cursor()
        self.dictionaries = dictionaries

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.raw.close()

    @property
    def description(self):
        if self.raw.description is None:
            return None
        Column = namedtuple(
            "Column", "name type_code display_size internal_size precision scale null_ok"
        )
        return [Column(*item) for item in self.raw.description]

    @property
    def rowcount(self):
        return self.raw.rowcount

    def execute(self, statement, parameters=None):
        compiled = render(statement) if isinstance(statement, sql.Composable) else statement
        values = parameters or ()
        values = (
            {k: bind_value(v) for k, v in values.items()}
            if isinstance(values, dict)
            else tuple(bind_value(v) for v in values)
        )
        self.connection.submit(self.raw, compiled, values)
        return self

    def _row(self, row):
        if row is None or not self.dictionaries:
            return row
        return dict(zip([item[0] for item in self.raw.description], row))

    def fetchone(self):
        return self._row(self.raw.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self.raw.fetchall()]

    def fetchmany(self, size):
        return [self._row(row) for row in self.raw.fetchmany(size)]


class SQLiteConnection:
    def __init__(self, raw):
        self.raw = raw

    def cursor(self, *, cursor_factory=None):
        return SQLiteCursor(self, dictionaries=cursor_factory is not None)

    def submit(self, cursor, statement, parameters, *, many=False):
        (cursor.executemany if many else cursor.execute)(statement, parameters)

    @commit_time
    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def cancel(self):
        self.raw.interrupt()

    def set_session(self, *, readonly):
        self.raw.execute("PRAGMA query_only = " + ("ON" if readonly else "OFF"))


class SharedSQLiteConnection(SQLiteConnection):
    """The outer catalog transaction owns durability; adapters own savepoints."""
    def __init__(self, session, access):
        self.session, self.access = session, access
        self.savepoint = session.begin_nested()
        super().__init__(session.connection().connection.driver_connection)
        self.previous_readonly = self.raw.execute("PRAGMA query_only").fetchone()[0]
        self.previous_timeout = self.raw.execute("PRAGMA busy_timeout").fetchone()[0]

    def commit(self):
        if self.savepoint.is_active:
            self.savepoint.commit()
        if self.access != "read":
            self.session.info["physical_write_pending"] = True

    def rollback(self):
        if self.savepoint.is_active:
            self.savepoint.rollback()

    def close(self):
        self.rollback()
        self.raw.set_progress_handler(None, 0)
        self.raw.execute(f"PRAGMA query_only = {self.previous_readonly}")
        self.raw.execute(f"PRAGMA busy_timeout = {self.previous_timeout}")


def register_converters():
    sqlite3.register_converter("DATETIME", _datetime)
    sqlite3.register_converter("TIMESTAMP", _datetime)
    sqlite3.register_converter("BOOLEAN", lambda v: v == b"1")
    sqlite3.register_converter("JSON", lambda v: json.loads(v.decode()))
    sqlite3.register_converter("DATE", lambda v: date.fromisoformat(v.decode()))
    sqlite3.register_converter("NUMERIC", lambda v: Decimal(v.decode()))
    sqlite3.register_converter("DECIMAL", lambda v: Decimal(v.decode()))


@contextmanager
def open_sqlite_connection(source, *, access, operation):
    require_data_source_access(source, access=access)
    if source.execution_identity is not None:
        from metatables.api.backend.backends.registry import backend_for
        facet = backend_for(source).access
        class RestrictedConnection(SQLiteConnection):
            _mt_restricted = True
            def submit(self, cursor, statement, parameters, *, many=False):
                facet.submit(cursor, statement, parameters, many=many)  # Grants, as for caller SQL.
            def commit(self):
                pass  # The access facet owns the transaction boundary.
            def rollback(self):
                pass
            def set_session(self, **kwargs):
                pass
        with facet.connection(source.execution_identity,
                write=access != "read", timeout=15000) as raw:
            yield RestrictedConnection(raw)
        return
    # A managed table is created only by its authorized Alembic migration.
    register_converters()
    context = source.operation_context
    if context is not None and context.owner == 'request':
        if context.source_uid != source.uid:
            raise ValueError('Operation context belongs to another DataSource')
        shared = SharedSQLiteConnection(context.session, access)
        try:
            shared.set_session(readonly=access == "read")
            yield shared
        finally:
            shared.close()
        return
    try:
        raw = sqlite3.connect(
            source.connection.path.as_uri() + "?mode=rw",
            uri=True,
            timeout=30,
            isolation_level=None,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
    except sqlite3.Error as exc:
        from metatables.api.backend.backends.adapters.postgresql_connection import (
            PhysicalConnectionUnavailable,
        )

        raise PhysicalConnectionUnavailable() from exc
    try:
        try:
            raw.execute("PRAGMA foreign_keys = ON")
            raw.execute("PRAGMA busy_timeout = 5000")
            raw.execute("PRAGMA query_only = " + ("ON" if access == "read" else "OFF"))
            raw.execute("BEGIN" if access == "read" else "BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            from metatables.api.backend.backends.adapters.postgresql_connection import (
                PhysicalConnectionUnavailable,
            )

            raise PhysicalConnectionUnavailable() from exc
        yield SQLiteConnection(raw)
    finally:
        raw.close()


def configure_cursor(cursor, *, readonly=False, statement_timeout_ms=30000, lock_timeout_ms=5000):
    if getattr(cursor.connection, "_mt_restricted", False) and isinstance(cursor, SQLiteCursor):
        return
    if isinstance(cursor, SQLiteCursor):
        deadline = time.monotonic() + statement_timeout_ms / 1000
        cursor.connection.raw.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        cursor.connection.raw.execute(f"PRAGMA busy_timeout = {int(lock_timeout_ms)}")
        if readonly:
            cursor.connection.set_session(readonly=True)
    else:
        if readonly:
            cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = %s", (statement_timeout_ms,))
        cursor.execute("SET LOCAL lock_timeout = %s", (lock_timeout_ms,))


def lock_relation(cursor, relation):
    # BEGIN IMMEDIATE already holds the SQLite writer lock.
    if not isinstance(cursor, SQLiteCursor):
        cursor.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(relation))


def insert_rows(cursor, statement, rows):
    if isinstance(cursor, SQLiteCursor):
        query = render(statement)
        query = query.removesuffix("?") + "(" + ", ".join("?" for _ in rows[0]) + ")"
        values = [tuple(bind_value(v) for v in row) for row in rows]
        cursor.connection.submit(cursor.raw, query, values, many=True)
    else:
        from psycopg2.extras import execute_values

        execute_values(cursor, statement.as_string(cursor.connection), rows, page_size=1000)


def drop_relations(cursor, identities, *, cascade=False):
    if isinstance(cursor, SQLiteCursor):
        selected = {identity.strings[-1] for identity in identities}
        for identity in identities:
            if len(identity.strings) > 1:
                normalize_schema(identity.strings[0])
        tables = [
            row[0]
            for row in cursor.connection.raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        ]
        dependencies = {name: set() for name in selected}
        for name in tables:
            quoted = '"' + name.replace('"', '""') + '"'
            parents = {
                row[2]
                for row in cursor.connection.raw.execute(f"PRAGMA foreign_key_list({quoted})")
            } - {name}
            if name not in selected and parents & selected:
                raise sqlite3.IntegrityError("Unselected physical table depends on the drop target")
            if name in selected:
                dependencies[name] = parents & selected
        order = []
        while dependencies:
            referenced = set().union(*dependencies.values())
            leaves = set(dependencies) - referenced
            if not leaves:
                raise sqlite3.IntegrityError("Cyclic SQLite table drops are unsupported")
            for name in sorted(leaves):
                order.append(name)
                dependencies.pop(name)
        for name in order:
            cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(name)))
    else:
        cursor.execute(
            sql.SQL("DROP TABLE IF EXISTS {} " + ("CASCADE" if cascade else "RESTRICT")).format(
                sql.SQL(", ").join(identities)
            )
        )


def affected_row_count(connection, *, operation, reported, fetched):
    if isinstance(connection, SQLiteConnection):
        if operation == "select":
            return len(fetched)
        return connection.raw.execute("SELECT changes()").fetchone()[0]
    return reported

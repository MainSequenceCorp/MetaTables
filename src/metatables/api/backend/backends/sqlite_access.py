"""SQLite's engine authorizer is the local implementation of table grants."""

import sqlite3
from contextlib import contextmanager
from time import monotonic

from metatables.api.backend.backends.access import DatabaseAccess, referential_action
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import Base, SQLSecurityState


class SQLiteAccess(DatabaseAccess):
    incremental = True
    statement_lists = True

    def submit(self, cursor, statement, parameters):
        cursor.execute(statement, parameters)

    def transaction_intact(self, connection, cursor):
        # The authorizer already denies BEGIN, COMMIT, ROLLBACK and savepoints; an
        # error that makes SQLite roll back the whole transaction also shows here.
        return connection.in_transaction

    def cancel(self, connection, cursor):
        connection.interrupt()

    def initialize(self, session, *, revisions=None):
        state = session.get(SQLSecurityState, 1)
        if state is None:
            state = SQLSecurityState(id=1, ready=True, pending=True, manifest={})
            session.add(state)
        state.ready = True
        session.flush()
        self.reconcile(session, inspect_objects=True)

    def validate_table(self, connection, table):
        name = table.physical_table_name
        if name in set(Base.metadata.tables) | {
            "metatables_catalog_version",
            "metatables_bootstrap_progress",
        } or name.startswith("sqlite_"):
            raise SQLExecutionError(code="catalog_table_registration_denied")
        kind = connection.exec_driver_sql(
            "SELECT type FROM sqlite_master WHERE name=?", (name,)
        ).scalar()
        if kind == "view":
            if table.table_contract.get("physical", {}).get("relation_kind", "table") != "view":
                raise SQLExecutionError(code="relation_kind_mismatch")
            self.backend.tables.relations.validate_runtime_view(connection, "main", name)
            return False
        if kind != "table":
            raise SQLExecutionError(code="ordinary_table_required")
        # Fetch every row: an unfinished statement pins a stale WAL snapshot on the
        # pooled connection, and its next BEGIN IMMEDIATE fails with BUSY_SNAPSHOT.
        if not any(
            row[1] == name and row[2] == "table"
            for row in connection.exec_driver_sql("PRAGMA table_list").all()
        ):
            raise SQLExecutionError(code="ordinary_table_required")
        triggers = connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (name,)
        ).first()
        return triggers is None

    def cascade_targets(self, connection, table):
        targets = set()
        for (candidate,) in connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ):
            identifier = '"' + candidate.replace('"', '""') + '"'
            for foreign_key in connection.exec_driver_sql(f"PRAGMA foreign_key_list({identifier})"):
                if foreign_key[2] == table.physical_table_name and (
                    foreign_key[5] not in {"RESTRICT", "NO ACTION"}
                    or foreign_key[6] not in {"RESTRICT", "NO ACTION"}
                ):
                    targets.add(
                        (
                            "main",
                            candidate,
                            referential_action(foreign_key[6]),
                            referential_action(foreign_key[5]),
                        )
                    )
        return targets

    def apply(self, session, desired, previous, *, full=True):
        # The immutable grant snapshot is installed on each dedicated connection.
        return None

    @contextmanager
    def connection(self, identity, *, write, timeout):
        from metatables.api.backend.backends.adapters.sqlite_connection import register_converters

        register_converters()
        context = self.source.operation_context
        borrowed = context is not None and context.session is not None
        raw = (
            context.session.connection().connection.driver_connection
            if borrowed
            else sqlite3.connect(
                self.source.connection.path.as_uri() + "?mode=rw",
                uri=True,
                isolation_level=None,
                timeout=min(timeout / 1000, 30),
                detect_types=sqlite3.PARSE_DECLTYPES,
                cached_statements=0,
            )
        )
        readable = {name for _, name in identity.readable}
        writable = {name for _, name in identity.writable} if write else set()
        deadline = monotonic() + timeout / 1000

        def authorize(action, first, second, database, origin):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_FUNCTION):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and database is None and second == "":
                database = "main"
            if database != "main":
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and first in readable:
                return sqlite3.SQLITE_OK
            if (
                action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
                and first in writable
                and origin is None
            ):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        try:
            if not borrowed:
                raw.execute("PRAGMA foreign_keys=ON")
                raw.execute("PRAGMA trusted_schema=OFF")
                raw.execute("PRAGMA query_only=" + ("OFF" if write else "ON"))
                raw.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            raw.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            raw.set_authorizer(authorize)
            yield raw
            raw.set_authorizer(None)
            if not borrowed:
                raw.commit()
        except BaseException:
            raw.set_authorizer(None)
            if not borrowed:
                raw.rollback()
            raise
        finally:
            raw.set_progress_handler(None, 0)
            if not borrowed:
                raw.close()

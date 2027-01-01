"""SQLite's engine authorizer is the local implementation of table grants."""

import sqlite3
from contextlib import contextmanager
from time import monotonic

from metatables.api.backend.backends.access import DatabaseAccess, referential_action
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import Base, SQLSecurityState
from metatables.api.request_timing import commit_time

# Referential actions that change the referencing rows.
ACTIONS = {"CASCADE", "SET NULL", "SET DEFAULT"}
# Each open restricted connection's grants.
GRANTS = {}


def foreign_keys(connection):
    """Every foreign key in main as (referencing table, referenced table, on_update, on_delete)."""
    rows = connection.execute(
        'SELECT t.name, k."table", k.on_update, k.on_delete FROM sqlite_master AS t '
        "LEFT JOIN pragma_foreign_key_list(t.name, 'main') AS k WHERE t.type = 'table'"
    ).fetchall()
    # SQLite finds a key's referenced table by name, case-insensitively in ASCII only.
    tables = {name.encode().lower(): name for name, *_ in rows}
    return [
        (child, tables[parent.encode().lower()], on_update, on_delete)
        for child, parent, on_update, on_delete in rows
        if parent is not None and parent.encode().lower() in tables
    ]


class TableGrants:
    """A caller's table grants as SQLite's authorizer callback (ADR 0007).

    SQLite asks about the reads and writes it makes to enforce foreign keys exactly as
    it asks about the statement's own. A write depends only on the written table's
    grants: what a foreign key does belongs to the referencing table. So when the
    grants deny a write statement, ``allow_foreign_keys`` compiles it again with
    foreign keys off. If that passes, everything the statement names, directly or
    through a view or trigger, is granted, and the rest was enforcement; the grants
    then also allow, for that statement only, the tables its foreign keys reach.
    """

    def __init__(self, readable, writable):
        self.readable, self.writable = readable, writable
        self.keys = None  # foreign_keys(), read the first time they are needed.
        self.written = None  # The tables a statement writes, while it is being checked.
        self.reads = self.writes = frozenset()  # What its foreign keys reach.
        # Every table a write was allowed on, its foreign keys' actions included, for
        # the whole connection: the tables whose statistics may need a rebuild (#117).
        self.changed = set()

    def __call__(self, action, table, column, database, origin):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and database is None and column == "":
            database = "main"
        if database != "main":
            return sqlite3.SQLITE_DENY
        # `origin` names the trigger, view or CTE an access comes from; enforcement has none.
        if action == sqlite3.SQLITE_READ and (
            table in self.readable or origin is None and table in self.reads
        ):
            return sqlite3.SQLITE_OK
        if (
            action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            and origin is None
        ):
            if table in self.writable:
                if self.written is not None:
                    self.written.add(table)
                self.changed.add(table)
                return sqlite3.SQLITE_OK
            if action != sqlite3.SQLITE_INSERT and table in self.writes:
                self.changed.add(table)
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def allow_foreign_keys(self, connection, statement, parameters):
        """Allow the tables only ``statement``'s foreign keys reach, if it names no others."""
        enforced = connection.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY)
        self.written = set()
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, False)
        try:
            # Compiled for the authorizer only: EXPLAIN never runs the statement.
            connection.execute("EXPLAIN " + statement, parameters).close()
        except sqlite3.Error:
            return False
        finally:
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, enforced)
            written, self.written = self.written, None
        if not written:
            return False
        if self.keys is None:
            connection.set_authorizer(None)
            try:
                self.keys = foreign_keys(connection)
            except sqlite3.Error:
                return False
            finally:
                connection.set_authorizer(self)
        reads, writes, pending = set(), set(), list(written)
        while pending:
            table = pending.pop()
            for child, parent, on_update, on_delete in self.keys:
                if child == table:
                    reads.add(parent)  # Its keys look up the rows they reference.
                if parent == table:
                    reads.add(child)  # Keys into it look for rows that reference it,
                    if {on_update, on_delete} & ACTIONS and child not in writes:
                        writes.add(child)  # and their actions change those rows.
                        pending.append(child)
        self.reads, self.writes = reads, writes
        return True


class SQLiteAccess(DatabaseAccess):
    incremental = True
    statement_lists = True

    def submit(self, cursor, statement, parameters, *, many=False):
        execute = cursor.executemany if many else cursor.execute
        try:
            execute(statement, parameters)
        except sqlite3.DatabaseError as denied:
            grants = GRANTS.get(cursor.connection)
            if (
                getattr(denied, "sqlite_errorcode", None) != sqlite3.SQLITE_AUTH
                or grants is None
                or not grants.allow_foreign_keys(
                    cursor.connection, statement, parameters[0] if many else parameters)
            ):
                raise
            try:
                execute(statement, parameters)
            finally:
                grants.reads = grants.writes = frozenset()

    def transaction_intact(self, connection, cursor):
        # The authorizer already denies BEGIN, COMMIT, ROLLBACK and savepoints; an
        # error that makes SQLite roll back the whole transaction also shows here.
        return connection.in_transaction

    def written_relations(self, connection):
        # The authorizer is asked about every table a statement writes as SQLite compiles
        # it. Setting it expires cached statements, so each one compiles again in a use.
        grants = GRANTS.get(connection)
        return frozenset((None, name) for name in grants.changed) if grants else frozenset()

    def cancel(self, connection, cursor):
        connection.interrupt()

    database_roles = False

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
        grants = TableGrants(
            {name for _, name in identity.readable},
            {name for _, name in identity.writable} if write else set(),
        )
        deadline = monotonic() + timeout / 1000
        try:
            if not borrowed:
                raw.execute("PRAGMA foreign_keys=ON")
                raw.execute("PRAGMA trusted_schema=OFF")
                raw.execute("PRAGMA query_only=" + ("OFF" if write else "ON"))
                raw.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            raw.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            raw.set_authorizer(grants)
            GRANTS[raw] = grants
            yield raw
            raw.set_authorizer(None)
            if not borrowed:
                commit_time(raw.commit)()
        except BaseException:
            raw.set_authorizer(None)
            if not borrowed:
                raw.rollback()
            raise
        finally:
            GRANTS.pop(raw, None)
            raw.set_progress_handler(None, 0)
            if not borrowed:
                raw.close()

"""Where and why a time-index write failed, without what a driver's message reveals (#201)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID

import psycopg2
import pytest
import sqlalchemy as sa

from metatables.api.app.error_logging import response_summary
from metatables.api.backend.backends.constraint_violations import message_violation
from metatables.api.backend.backends.contracts import (
    SQLExecutionError,
    TimeIndexConstraintError,
    TimeIndexWriteFailed,
)
from metatables.api.backend.backends.database_failures import TRANSIENT, database_failure
from metatables.api.backend.backends.relational import RelationalTables


class PostgreSQLError(Exception):
    def __init__(self, pgcode):
        super().__init__('relation "private_table" VALUES (\'private-value\')')
        self.pgcode = pgcode


def odbc(state, text):
    return Exception(state, f"[{state}] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]{text}")


@pytest.mark.parametrize(("error", "expected"), [
    (PostgreSQLError("55P03"), ("lock_timeout", "55P03")),
    (PostgreSQLError("40P01"), ("deadlock", "40P01")),
    (PostgreSQLError("57014"), ("statement_timeout", "57014")),
    (PostgreSQLError("57P01"), ("connection_lost", "57P01")),
    (PostgreSQLError("53100"), ("resources_exhausted", "53100")),
    (PostgreSQLError("42501"), ("permission_denied", "42501")),
    (PostgreSQLError("42P01"), ("schema_mismatch", "42P01")),
    (PostgreSQLError("22001"), ("invalid_value", "22001")),
    (PostgreSQLError("23503"), ("constraint", "23503")),
    (PostgreSQLError("XX000"), ("unknown", "XX000")),
    (psycopg2.OperationalError("server closed the connection unexpectedly"), ("connection_lost", None)),
    (Exception(1205, "Lock wait timeout exceeded"), ("lock_timeout", "1205")),
    (Exception(1213, "Deadlock found when trying to get lock"), ("deadlock", "1213")),
    (Exception(2013, "Lost connection to MySQL server during query"), ("connection_lost", "2013")),
    (Exception(1105, "Unknown error"), ("unknown", "1105")),
    # MySQL says a table is missing only to a login with access to it (#213).
    (Exception(1142, "SELECT command denied to user for table 'private_table'"), ("permission_denied", "1142")),
    (Exception(1146, "Table 'private_table' doesn't exist"), ("schema_mismatch", "1146")),
    (Exception(1054, "Unknown column 'private_column' in 'field list'"), ("schema_mismatch", "1054")),
    # SQL Server's 1205 is a deadlock, where MySQL's is a lock timeout.
    (odbc("40001", "Transaction was deadlocked. (1205) (SQLExecDirectW)"), ("deadlock", "1205")),
    (odbc("42000", "Lock request time out period exceeded. (1222) (SQLExecDirectW)"), ("lock_timeout", "1222")),
    (odbc("42S02", "Invalid object name 'private_table'. (208) (SQLExecDirectW)"), ("schema_mismatch", "208")),
    (odbc("42S22", "Invalid column name 'private_column'. (207) (SQLExecDirectW)"), ("schema_mismatch", "207")),
    (odbc("42000", "Something else. (50000) (SQLExecDirectW)"), ("unknown", "50000")),
    (odbc("08S01", "TCP Provider: Error code 0x68 (104) (SQLExecDirectW)"), ("connection_lost", "08S01")),
    (RuntimeError("private-value"), ("unknown", None)),
])
def test_a_driver_error_becomes_a_cause_and_the_databases_own_code(error, expected):
    assert database_failure(error) == expected
    # SQLAlchemy hands MySQL's and SQL Server's errors over wrapped.
    assert database_failure(sa.exc.OperationalError("INSERT private", None, error)) == expected


def test_sqlite_names_its_own_errors(tmp_path):
    first, second = (sqlite3.connect(tmp_path / "busy.sqlite", timeout=0, isolation_level=None)
                     for _ in range(2))
    first.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError) as busy:
        second.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError) as missing:
        first.execute("SELECT * FROM missing")
    assert database_failure(busy.value) == ("lock_timeout", "SQLITE_BUSY")
    assert database_failure(missing.value) == ("unknown", "SQLITE_ERROR")
    first.close()
    second.close()


def test_every_cause_can_be_said_and_says_nothing_of_the_drivers_message():
    causes = {database_failure(PostgreSQLError(code))[0] for code in (
        "55P03", "40P01", "57014", "57P01", "53100", "42501", "42P01", "22001", "23503", "XX000")}
    assert causes == set(TimeIndexWriteFailed.CAUSES)
    assert TRANSIENT < causes
    for step in TimeIndexWriteFailed.STEPS:
        for code in ("55P03", "42P01", "XX000"):
            detail = TimeIndexWriteFailed.from_error(step, PostgreSQLError(code)).detail()
            assert detail["code"] == "physical_time_index_write_failed" and detail["step"] == step
            assert detail["transient"] is {"55P03": True, "42P01": False, "XX000": None}[code]
            assert "private" not in str(detail)


def test_the_log_line_names_the_step_and_cause_but_never_a_refused_value():
    failed = TimeIndexWriteFailed("lock", "lock_timeout", "55P03")
    assert response_summary(SimpleNamespace(detail=failed.detail())) == (
        "physical_time_index_write_failed: step=lock cause=lock_timeout database_code=55P03")
    refused = TimeIndexConstraintError("foreign_key", columns=("symbol",), value="private-value")
    assert response_summary(SimpleNamespace(detail=refused.detail())) == "time_index_constraint_violation"


@pytest.fixture
def relational(tmp_path):
    """The writer MySQL and SQL Server share, over SQLite: its steps are the same there."""
    engine = sa.create_engine(f"sqlite:///{tmp_path}/relational.sqlite")
    reading = sa.Table("reading", sa.MetaData(), sa.Column("at", sa.DateTime, primary_key=True),
                       sa.Column("symbol", sa.String(8), primary_key=True), sa.Column("value", sa.Float))
    reading.create(engine)

    @contextmanager
    def connection():
        with engine.connect() as opened:
            yield opened

    catalog = SimpleNamespace(
        configure_operation=lambda connection, write: None, physical_schema=lambda source, schema: None,
        validate_relations=lambda *arguments: None, lock_table=lambda connection, table: None,
        datetime_value=lambda value: value.replace(tzinfo=None),
    )
    tables = RelationalTables(SimpleNamespace(
        source=SimpleNamespace(execution_identity=None, storage_access_mode="read_write"),
        connection=connection, catalog=catalog, access=SimpleNamespace(cancel=lambda *arguments: None),
    ))

    def write(value, *, symbols=("A", "B")):
        return tables.write_chunk(
            physical_schema=None, physical_table_name="reading", time_index_name="at",
            identity_dimensions=("symbol",), allowed_columns=("at", "symbol", "value"), overwrite=True,
            records=[{"at": "2026-01-01T00:00:00Z", "symbol": symbol, "value": value} for symbol in symbols],
        )

    def values():
        with engine.connect() as opened:
            return opened.scalars(sa.select(reading.c.value).order_by(reading.c.symbol)).all()

    yield SimpleNamespace(engine=engine, catalog=catalog, write=write, values=values)
    engine.dispose()


@pytest.mark.parametrize(("step", "statement"), [
    ("replace", "DELETE"), ("insert", "INSERT"), ("statistics", "SELECT min("),
])
def test_the_shared_writer_names_the_failed_step_and_keeps_the_rows_as_they_were(relational, step, statement):
    relational.write(1.0)

    def fail(connection, cursor, sql, parameters, context, many):
        return ("DELETE FROM missing_relation", [()] if many else ()) if sql.startswith(statement) else (sql, parameters)

    sa.event.listen(relational.engine, "before_cursor_execute", fail, retval=True)
    with pytest.raises(TimeIndexWriteFailed) as failed:
        relational.write(2.0)
    sa.event.remove(relational.engine, "before_cursor_execute", fail)
    assert (failed.value.step, failed.value.cause, failed.value.database_code) == (step, "unknown", "SQLITE_ERROR")
    assert relational.values() == [1.0, 1.0]
    relational.write(2.0)
    assert relational.values() == [2.0, 2.0]


def test_the_shared_writer_reports_a_table_lock_it_could_not_take(relational):
    def busy(connection, table):
        raise SQLExecutionError(code="physical_write_lock_unavailable")

    relational.catalog.lock_table = busy
    with pytest.raises(TimeIndexWriteFailed) as failed:
        relational.write(1.0)
    assert (failed.value.step, failed.value.cause, failed.value.transient) == ("lock", "lock_timeout", True)
    assert relational.values() == []


def test_the_shared_writer_still_names_a_constraint_that_refuses_a_row(relational, monkeypatch):
    # The two databases' own wording is covered where it is read; SQLite words it otherwise.
    monkeypatch.setattr("metatables.api.backend.backends.constraint_violations.message_violation",
                        lambda text: TimeIndexConstraintError("unique"))
    with pytest.raises(TimeIndexConstraintError) as refused:
        relational.write(1.0, symbols=("A", "A"))
    assert refused.value.kind == "unique"
    assert relational.values() == []


# What the two servers say to a login that cannot read the referenced table (#211).
REFUSED_REFERENCE = {
    "mysql": "(1452, 'Cannot add or update a child row: a foreign key constraint fails')",
    "mssql": "('23000', '[23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]The INSERT statement "
             'conflicted with the FOREIGN KEY constraint "{constraint}". The conflict occurred in database '
             "\"mt\", table \"dbo.private_table\", column \\'symbol\\'. (547) (SQLExecDirectW)')",
}
BATCH, MISSING_BATCH = UUID(int=1), UUID(int=2)


@pytest.fixture(params=sorted(REFUSED_REFERENCE))
def referencing(request, tmp_path, monkeypatch):
    """The shared writer on a table with foreign keys that only the DataSource's own login sees."""
    metadata = sa.MetaData()
    instrument = sa.Table("instrument", metadata, sa.Column("symbol", sa.String(8), primary_key=True))
    batch = sa.Table("batch", metadata, sa.Column("uid", sa.Uuid, primary_key=True))
    quote = sa.Table(
        "quote", metadata, sa.Column("at", sa.DateTime, primary_key=True),
        sa.Column("symbol", sa.String(8), sa.ForeignKey("instrument.symbol", name="quote_symbol_fkey"), primary_key=True),
        sa.Column("batch_uid", sa.Uuid, sa.ForeignKey("batch.uid", name="quote_batch_fkey")),
        sa.Column("number", sa.Integer, unique=True),
        sa.Column("previous", sa.Integer, sa.ForeignKey("quote.number", name="quote_previous_fkey")),
    )
    engines, opened, said = {}, [], SimpleNamespace(constraint="quote_symbol_fkey")
    for login in ("caller", "data_source"):
        engines[login] = sa.create_engine(f"sqlite:///{tmp_path}/referencing.sqlite")
        sa.event.listen(engines[login], "connect", lambda raw, record: raw.execute("PRAGMA foreign_keys = ON"))
    metadata.create_all(engines["data_source"])
    with engines["data_source"].begin() as connection:
        connection.execute(sa.insert(instrument), [{"symbol": "A"}, {"symbol": "B"}])
        connection.execute(sa.insert(batch), {"uid": BATCH})

    def backend(login):
        @contextmanager
        def connection():
            assert not opened, "A write must not hold two connections to the server."
            opened.append(login)
            try:
                with engines[login].connect() as connected:
                    yield connected
            finally:
                opened.remove(login)
                used.append(login)

        result = SimpleNamespace(
            source=SimpleNamespace(execution_identity=None, storage_access_mode="read_write"),
            connection=connection, access=SimpleNamespace(cancel=lambda *arguments: None),
            catalog=SimpleNamespace(
                configure_operation=lambda connection, write: None, physical_schema=lambda source, schema: None,
                validate_relations=lambda *arguments: None, lock_table=lambda connection, table: None,
                datetime_value=lambda value: value.replace(tzinfo=None), column_type=lambda column: sa.Uuid()),
            as_data_source=lambda: backend("data_source"),
        )
        result.tables = RelationalTables(result)
        return result

    used = []
    monkeypatch.setattr(
        "metatables.api.backend.backends.constraint_violations.message_violation",
        lambda text: message_violation(REFUSED_REFERENCE[request.param].format(constraint=said.constraint)))

    def write(*rows):
        records = [{"at": f"2026-01-0{day}T00:00:00Z", "symbol": "A", "batch_uid": None, "number": day,
                    "previous": None, **row} for day, row in enumerate(rows, 1)]
        backend("caller").tables.write_chunk(
            physical_schema=None, physical_table_name="quote", time_index_name="at",
            identity_dimensions=("symbol",), allowed_columns=tuple(records[0]), overwrite=False,
            column_types={"batch_uid": "uuid"}, records=records)

    def refuse(constraint, *rows):
        said.constraint = constraint
        with pytest.raises(TimeIndexConstraintError) as refused:
            write(*rows)
        with engines["data_source"].connect() as connection:
            assert connection.scalar(sa.select(sa.func.count()).select_from(quote)) == 0
        return refused.value

    yield SimpleNamespace(write=write, refuse=refuse, used=used, engines=engines)
    for engine in engines.values():
        engine.dispose()


def test_the_data_sources_own_login_names_the_value_a_foreign_key_refused(referencing):
    refused = referencing.refuse("quote_symbol_fkey", {"symbol": "B"}, {"symbol": "C"})
    assert (refused.kind, refused.constraint, refused.columns, refused.value) == (
        "foreign_key", "quote_symbol_fkey", ("symbol",), "C")
    assert referencing.used == ["caller", "data_source"]
    assert isinstance(refused.__cause__, sa.exc.IntegrityError)


def test_a_refused_uuid_is_answered_as_text(referencing):
    refused = referencing.refuse("quote_batch_fkey", {"batch_uid": str(BATCH)}, {"batch_uid": str(MISSING_BATCH)})
    assert json.loads(json.dumps(refused.detail())) == {
        "code": "time_index_constraint_violation", "kind": "foreign_key", "constraint": "quote_batch_fkey",
        "columns": ["batch_uid"], "value": str(MISSING_BATCH),
        "message": f"batch_uid = '{MISSING_BATCH}' has no row in the table that foreign key "
                   "quote_batch_fkey references.",
    }


def test_a_row_of_the_same_chunk_is_not_the_missing_reference(referencing):
    # The write is undone before the lookup, so the chunk's own rows are not in the table.
    refused = referencing.refuse("quote_previous_fkey", {}, {"previous": 1}, {"previous": 9})
    assert (refused.constraint, refused.columns, refused.value) == ("quote_previous_fkey", ("previous",), 9)


def test_a_failed_lookup_keeps_the_answer_without_the_value(referencing, caplog):
    def fail(connection, cursor, sql, parameters, context, many):
        raise sqlite3.OperationalError("private-value")

    sa.event.listen(referencing.engines["data_source"], "before_cursor_execute", fail)
    with pytest.raises(TimeIndexConstraintError) as refused:
        referencing.write({"symbol": "C"})
    assert (refused.value.kind, refused.value.value) == ("foreign_key", None)
    assert "Looking up a refused foreign key's value failed" in caplog.text
    assert "private-value" not in caplog.text


@pytest.mark.parametrize("engine", ["mysql", "mssql"])
def test_the_lookup_signs_in_as_the_data_source_and_not_as_the_caller(engine, monkeypatch):
    from metatables.api.backend.backends import connection_pool
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        RuntimeDataSource,
    )

    logins = []

    def signed_in(source, catalog, *, reuse):
        logins.append((source.connection.database_user, reuse))
        return sa.create_engine("sqlite://")

    monkeypatch.setattr(connection_pool, "pooled_engine", signed_in)
    source = RuntimeDataSource(
        uid=UUID(int=3), class_type=engine, status="AVAILABLE", storage_access_mode="read_write",
        connection=ConnectionSettings(host="db", port=1, database_name="mt", database_user="metatables",
                                      password="unused", ssl_mode="disable", default_schema="public",
                                      default_charset=None, connection_timezone=None, tls_ca_certificate=None,
                                      tls_client_certificate=None, tls_client_key=None),
        execution_identity=SimpleNamespace(role="caller", password="unused", readable=(), writable=()),
    )
    backend = backend_for(source)
    for opened in (backend, backend.as_data_source()):
        with opened.connection():
            pass
    # A caller's connection is closed after its use; the DataSource's own is kept (ADR 0022).
    assert logins == [("caller", False), ("metatables", True)]

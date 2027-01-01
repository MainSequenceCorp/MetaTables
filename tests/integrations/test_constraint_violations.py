"""Which constraint refused a time-index row, as each engine tells it (#157)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from metatables.api.backend.backends.constraint_violations import (
    message_violation,
    missing_reference,
    postgresql_violation,
    sqlite_reference_violation,
    sqlite_violation,
    with_reference,
)
from metatables.api.backend.backends.contracts import TimeIndexConstraintError


def described(violation):
    return violation.kind, violation.constraint, violation.columns, violation.value


class PostgreSQLError(Exception):
    def __init__(self, pgcode, *, constraint=None, column=None, detail=None):
        self.pgcode = pgcode
        self.diag = SimpleNamespace(constraint_name=constraint, column_name=column, message_detail=detail)


@pytest.mark.parametrize(("error", "expected"), [
    (PostgreSQLError("23503", constraint="ledger_currency_fkey",
                     detail='Key (currency)=(USD) is not present in table "asset".'),
     ("foreign_key", "ledger_currency_fkey", ("currency",), "USD")),
    (PostgreSQLError("23505", constraint="ledger_pkey",
                     detail="Key (time_index, currency)=(2026-01-01 00:00:00+00, USD) already exists."),
     ("unique", "ledger_pkey", ("time_index", "currency"), ["2026-01-01 00:00:00+00", "USD"])),
    (PostgreSQLError("23502", column="amount"), ("not_null", None, ("amount",), None)),
    (PostgreSQLError("23514", constraint="ledger_amount_check", detail="Failing row contains (…)."),
     ("check", "ledger_amount_check", (), None)),
])
def test_postgresql_names_the_constraint_and_the_key(error, expected):
    assert described(postgresql_violation(error)) == expected


def test_a_failure_that_is_no_constraint_stays_unclassified():
    assert postgresql_violation(PostgreSQLError("40001")) is None
    assert message_violation("(2013, 'Lost connection to MySQL server during query')") is None


@pytest.mark.parametrize(("message", "expected"), [
    ("(1452, 'Cannot add or update a child row: a foreign key constraint fails (`mt`.`ledger`, "
     "CONSTRAINT `ledger_currency_fkey` FOREIGN KEY (`currency`) REFERENCES `asset` (`symbol`))')",
     ("foreign_key", "ledger_currency_fkey", ("currency",), None)),
    ("(1062, \"Duplicate entry '2026-01-01 00:00:00-USD' for key 'ledger.PRIMARY'\")",
     ("unique", "PRIMARY", (), "2026-01-01 00:00:00-USD")),
    ("(1048, \"Column 'amount' cannot be null\")", ("not_null", None, ("amount",), None)),
    ("(3819, \"Check constraint 'ledger_amount_check' is violated.\")",
     ("check", "ledger_amount_check", (), None)),
    ("[23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]The INSERT statement conflicted "
     "with the FOREIGN KEY constraint \"ledger_currency_fkey\". The conflict occurred in database "
     "\"mt\", table \"dbo.asset\", column 'symbol'. (547) (SQLExecDirectW)",
     ("foreign_key", "ledger_currency_fkey", (), None)),
    ("[23000] [SQL Server]Violation of PRIMARY KEY constraint 'PK_ledger'. Cannot insert duplicate "
     "key in object 'dbo.ledger'. The duplicate key value is (USD). (2627)",
     ("unique", "PK_ledger", (), "USD")),
    ("[23000] [SQL Server]Cannot insert duplicate key row in object 'dbo.ledger' with unique index "
     "'ix_ledger'. The duplicate key value is (USD). (2601)",
     ("unique", "ix_ledger", (), "USD")),
    ("[23000] [SQL Server]Cannot insert the value NULL into column 'amount', table 'mt.dbo.ledger'; "
     "column does not allow nulls. INSERT fails. (515)",
     ("not_null", None, ("amount",), None)),
])
def test_mysql_and_sql_server_messages_name_what_they_tell(message, expected):
    assert described(message_violation(message)) == expected


def test_sqlite_finds_the_refused_key_and_value_it_does_not_name():
    raw = sqlite3.connect(":memory:", isolation_level=None)
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("CREATE TABLE asset (symbol TEXT PRIMARY KEY, venue TEXT, UNIQUE (venue, symbol))")
    raw.execute("INSERT INTO asset VALUES ('SPY', 'X')")
    raw.execute(
        "CREATE TABLE ledger (at TEXT NOT NULL, currency TEXT REFERENCES asset, venue TEXT, "
        "CONSTRAINT ledger_listing FOREIGN KEY (venue, currency) REFERENCES asset (venue, symbol))"
    )
    records = [
        {"at": "1", "currency": "SPY", "venue": "X"},
        {"at": "2", "currency": None, "venue": "X"},  # A null refers to nothing.
        {"at": "3", "currency": "SPY", "venue": "Y"},
    ]
    with pytest.raises(sqlite3.IntegrityError) as refused:
        raw.executemany("INSERT INTO ledger VALUES (:at, :currency, :venue)", records)
    violation = sqlite_violation(refused.value)
    assert described(violation) == ("foreign_key", None, (), None)
    found = sqlite_reference_violation(raw, "ledger", records, violation)
    assert described(found) == ("foreign_key", "ledger_listing", ("venue", "currency"), ["Y", "SPY"])
    assert found.message == "venue, currency = ('Y', 'SPY') has no row in the table that foreign key ledger_listing references."

    records = [{"at": "4", "currency": "QQQ", "venue": None}]
    with pytest.raises(sqlite3.IntegrityError) as refused:
        raw.executemany("INSERT INTO ledger VALUES (:at, :currency, :venue)", records)
    found = sqlite_reference_violation(raw, "ledger", records, sqlite_violation(refused.value))
    # An unnamed key answers to the name PostgreSQL would give it.
    assert described(found) == ("foreign_key", "ledger_currency_fkey", ("currency",), "QQQ")


def test_sqlite_names_the_columns_of_other_constraints():
    raw = sqlite3.connect(":memory:")
    raw.execute("CREATE TABLE t (a TEXT NOT NULL, c INT, CONSTRAINT positive CHECK (c > 0), UNIQUE (a, c))")
    raw.execute("INSERT INTO t VALUES ('x', 1)")
    cases = {
        "INSERT INTO t VALUES (NULL, 1)": ("not_null", None, ("a",), None),
        "INSERT INTO t VALUES ('x', 0)": ("check", "positive", (), None),
        "INSERT INTO t VALUES ('x', 1)": ("unique", None, ("a", "c"), None),
    }
    for statement, expected in cases.items():
        with pytest.raises(sqlite3.IntegrityError) as refused:
            raw.execute(statement)
        assert described(sqlite_violation(refused.value)) == expected


def test_a_lookup_budget_leaves_the_value_unknown(monkeypatch):
    from metatables.api.backend.backends import constraint_violations

    monkeypatch.setattr(constraint_violations, "MAX_REFERENCE_LOOKUPS", 2)
    records = [{"k": value} for value in ("a", "a", "b", "c")]
    asked = []

    def exists(position, value):
        asked.append(value)
        return value != ("c",)

    assert missing_reference([("key", ("k",))], records, exists) is None
    assert asked == [("a",), ("b",)]


def test_the_answer_carries_code_kind_and_message():
    error = TimeIndexConstraintError("not_null", None, ("amount",))
    assert error.code == "time_index_constraint_violation"
    assert error.detail()["message"] == "amount cannot be null."


def test_a_looked_up_value_is_answered_as_text():
    key = ("ledger_listing", ("at", "venue"))
    found = with_reference(TimeIndexConstraintError("foreign_key"), [key],
                           (0, (datetime(2026, 1, 1, 8, tzinfo=timezone.utc), "X")))
    assert found.detail()["value"] == ["2026-01-01T08:00:00+00:00", "X"]
    assert found.message.startswith("at, venue = ('2026-01-01T08:00:00+00:00', 'X') has no row")

"""Why a database refused a statement, in words that are safe to show (#201).

``database_failure`` turns a driver's error into a cause and the database's own code:
the SQLSTATE, or the number or name the engine uses instead. Neither carries SQL, row
values, relation names or connection details, which a driver's message can.
"""

from __future__ import annotations

import re

UNKNOWN = "unknown"
LOCK_TIMEOUT = "lock_timeout"
# Causes that can pass on their own: the same statement may succeed later.
TRANSIENT = frozenset({
    LOCK_TIMEOUT, "deadlock", "statement_timeout", "connection_lost", "resources_exhausted",
})

# PostgreSQL's SQLSTATE, and SQL Server's as ODBC reports it: the code, else its class.
_SQLSTATES = {
    "55P03": LOCK_TIMEOUT, "40P01": "deadlock", "40001": "deadlock",
    "57014": "statement_timeout", "HY008": "statement_timeout", "HYT00": "statement_timeout",
    "HYT01": "connection_lost",
    "57P01": "connection_lost", "57P02": "connection_lost", "57P03": "connection_lost",
    "42501": "permission_denied",
    "08": "connection_lost", "53": "resources_exhausted", "22": "invalid_value",
    "23": "constraint", "42": "schema_mismatch",
}


def _numbers(**causes):
    return {number: cause for cause, numbers in causes.items() for number in numbers}


_MYSQL = _numbers(
    lock_timeout=(1205, 3572), deadlock=(1213,), statement_timeout=(1317, 3024),
    connection_lost=(0, 1053, 1927, 2006, 2013), resources_exhausted=(1021, 1040, 1041, 1114),
    permission_denied=(1044, 1142, 1143, 1227), constraint=(1048, 1062, 1451, 1452, 3819),
    invalid_value=(1264, 1265, 1292, 1366, 1406, 1411, 3140), schema_mismatch=(1054, 1136, 1146, 1364),
)
_SQL_SERVER = _numbers(
    lock_timeout=(1222,), deadlock=(1205,), resources_exhausted=(701, 1105, 9002),
    permission_denied=(229, 230, 262), constraint=(515, 547, 2601, 2627),
    invalid_value=(241, 242, 245, 2628, 8114, 8115, 8152), schema_mismatch=(207, 208, 213),
)
_SQLITE = {
    "SQLITE_BUSY": LOCK_TIMEOUT, "SQLITE_LOCKED": LOCK_TIMEOUT, "SQLITE_INTERRUPT": "statement_timeout",
    "SQLITE_FULL": "resources_exhausted", "SQLITE_AUTH": "permission_denied",
    "SQLITE_READONLY": "permission_denied", "SQLITE_CONSTRAINT": "constraint",
    "SQLITE_MISMATCH": "invalid_value", "SQLITE_TOOBIG": "invalid_value",
}
# "... (1222) (SQLExecDirectW)": the server's number, as the ODBC driver prints it.
_SQL_SERVER_NUMBER = re.compile(r"\((\d{2,5})\) \(SQL\w+\)")
_SQLSTATE = re.compile(r"[0-9A-Z]{5}")


def _sqlstate_cause(code: str) -> str:
    return _SQLSTATES.get(code) or _SQLSTATES.get(code[:2], UNKNOWN)


def database_failure(exc: BaseException) -> tuple[str, str | None]:
    """The cause and the database's code of a psycopg2, sqlite3 or SQLAlchemy error."""
    exc = getattr(exc, "orig", None) or exc  # SQLAlchemy wraps the driver's error.
    if code := getattr(exc, "pgcode", None):
        return _sqlstate_cause(code), code
    if name := getattr(exc, "sqlite_errorname", None):
        # An extended name starts with its primary one: SQLITE_BUSY_SNAPSHOT.
        return _SQLITE.get("_".join(name.split("_")[:2]), UNKNOWN), name
    first = exc.args[0] if exc.args else None
    if isinstance(first, int):
        return _MYSQL.get(first, UNKNOWN), str(first)
    if isinstance(first, str) and len(exc.args) > 1 and _SQLSTATE.fullmatch(first):
        number = _SQL_SERVER_NUMBER.search(str(exc.args[1]))
        if number and (int(number[1]) in _SQL_SERVER or first == "42000"):
            # 42000 is ODBC's general error: only the server's number tells the cause.
            return _SQL_SERVER.get(int(number[1]), UNKNOWN), number[1]
        return _sqlstate_cause(first), first
    # The connection ended before the server could answer with a code.
    lost = type(exc).__module__.startswith("psycopg2") and type(exc).__name__ in {
        "OperationalError", "InterfaceError"}
    return ("connection_lost" if lost else UNKNOWN), None

"""Which constraint refused a time-index row, and the value it refused (#157).

A write that a constraint refuses answers ``TimeIndexConstraintError``: the kind of
constraint, its name, its columns and the offending value, each when it is known.
The database says what it can. PostgreSQL names everything; SQLite, MySQL and
SQL Server name some of it, and a foreign key's missing value is looked up in the
referenced table the way enforcement looked it up, whatever the caller may read
(ADR 0007). Only values the caller sent, and names from the written table's own
definition, ever reach the answer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence

from metatables.api.backend.backends.contracts import TimeIndexConstraintError

# At most this many lookups look for a foreign key's missing value; then it stays unknown.
MAX_REFERENCE_LOOKUPS = 1000

_POSTGRESQL_KINDS = {
    "23502": "not_null",
    "23503": "foreign_key",
    "23505": "unique",
    "23514": "check",
    "23P01": "exclusion",
}
_SQLITE_KINDS = {
    "SQLITE_CONSTRAINT_NOTNULL": "not_null",
    "SQLITE_CONSTRAINT_FOREIGNKEY": "foreign_key",
    "SQLITE_CONSTRAINT_UNIQUE": "unique",
    "SQLITE_CONSTRAINT_PRIMARYKEY": "unique",
    "SQLITE_CONSTRAINT_CHECK": "check",
}
_KEY = re.compile(r"^Key \((?P<columns>.*)\)=\((?P<value>.*)\) (?:is not present|already exists)", re.S)
_SQLITE_COLUMNS = re.compile(r"constraint failed: (?P<columns>.+)$")
# MySQL and SQL Server, as their drivers print them.
_MESSAGES = (
    ("unique", re.compile(r"Duplicate entry '(?P<value>.*)' for key '(?:[^'.]*\.)?(?P<constraint>[^']+)'", re.S)),
    ("foreign_key", re.compile(r"CONSTRAINT `(?P<constraint>[^`]+)` FOREIGN KEY \((?P<columns>[^)]*)\)")),
    # All that MySQL says to a login that cannot read the referenced table (#211).
    ("foreign_key", re.compile(r"Cannot add or update a child row: a foreign key constraint fails")),
    ("not_null", re.compile(r"Column '(?P<columns>[^']+)' cannot be null")),
    ("check", re.compile(r"Check constraint '(?P<constraint>[^']+)' is violated")),
    ("foreign_key", re.compile(r'conflicted with the FOREIGN KEY constraint "(?P<constraint>[^"]+)"')),
    ("check", re.compile(r'conflicted with the CHECK constraint "(?P<constraint>[^"]+)"')),
    ("unique", re.compile(
        r"Violation of (?:PRIMARY|UNIQUE) KEY constraint '(?P<constraint>[^']+)'.*?"
        r"duplicate key value is \((?P<value>.*?)\)\.", re.S)),
    ("unique", re.compile(
        r"with unique index '(?P<constraint>[^']+)'.*?duplicate key value is \((?P<value>.*?)\)\.", re.S)),
    ("not_null", re.compile(r"Cannot insert the value NULL into column '(?P<columns>[^']+)'")),
)


def _names(text: str) -> tuple[str, ...]:
    return tuple(part.strip().strip('`"') for part in text.split(","))


def _value(text: str, columns: Sequence[str]) -> object:
    parts = [part.strip() for part in text.split(",")]
    return parts if len(columns) > 1 and len(parts) == len(columns) else text


def postgresql_violation(exc: BaseException) -> TimeIndexConstraintError | None:
    """PostgreSQL's answer, from the error's SQLSTATE and diagnostics."""
    kind = _POSTGRESQL_KINDS.get(getattr(exc, "pgcode", None) or "")
    if kind is None:
        return None
    diag = exc.diag
    columns: tuple[str, ...] = (diag.column_name,) if diag.column_name else ()
    value = None
    match = _KEY.match(diag.message_detail or "")
    if match:
        columns = _names(match["columns"])
        value = _value(match["value"], columns)
    return TimeIndexConstraintError(kind, diag.constraint_name, columns, value)


def sqlite_violation(exc: BaseException) -> TimeIndexConstraintError | None:
    """SQLite's answer: the kind and, except for a foreign key, the columns."""
    kind = _SQLITE_KINDS.get(getattr(exc, "sqlite_errorname", None) or "")
    if kind is None:
        return None
    match = _SQLITE_COLUMNS.search(str(exc))
    if kind == "check":
        return TimeIndexConstraintError(kind, match["columns"] if match else None)
    columns = tuple(part.strip().rsplit(".", 1)[-1] for part in match["columns"].split(",")) if match else ()
    return TimeIndexConstraintError(kind, None, columns)


def message_violation(text: str) -> TimeIndexConstraintError | None:
    """MySQL's or SQL Server's answer, read from the driver's message."""
    for kind, pattern in _MESSAGES:
        match = pattern.search(text)
        if match:
            found = match.groupdict()
            columns = _names(found["columns"]) if found.get("columns") else ()
            value = found.get("value")
            return TimeIndexConstraintError(kind, found.get("constraint"), columns, value)
    return None


def missing_reference(
    keys: Iterable[tuple[str | None, Sequence[str]]],
    records: Sequence[Mapping[str, object]],
    exists: Callable[[int, tuple[object, ...]], bool],
) -> tuple[int, tuple[object, ...]] | None:
    """The first key and value the records send that ``exists`` does not find.

    ``keys`` are the written table's foreign keys as (name, columns); ``exists(i, value)``
    asks whether key ``i`` finds ``value``. A value with a null column refers to nothing.
    """
    lookups = 0
    for position, (_, columns) in enumerate(keys):
        if not columns or any(name not in records[0] for name in columns):
            continue
        seen = set()
        for record in records:
            value = tuple(record[name] for name in columns)
            if any(item is None for item in value):
                continue
            marker = repr(value)
            if marker in seen:
                continue
            seen.add(marker)
            lookups += 1
            if lookups > MAX_REFERENCE_LOOKUPS:
                return None
            if not exists(position, value):
                return position, value
    return None


def with_reference(
    violation: TimeIndexConstraintError,
    keys: Sequence[tuple[str | None, Sequence[str]]],
    found: tuple[int, tuple[object, ...]] | None,
) -> TimeIndexConstraintError:
    from metatables.api.backend.backends.relational import json_value

    if found is None:
        return violation
    position, value = found
    name, columns = keys[position]
    # The API made UUIDs and timestamps of the caller's text; the answer is JSON (#212).
    value = json_value(value)
    return TimeIndexConstraintError(
        "foreign_key", name or violation.constraint, tuple(columns),
        value[0] if len(value) == 1 else value,
    )


_SQLITE_FOREIGN_KEY = re.compile(
    r'CONSTRAINT\s+("(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|\w+)\s+FOREIGN\s+KEY\s*\(([^)]*)\)', re.I
)


def _unquote(name: str) -> str:
    name = name.strip()
    if name[:1] in '"`[':
        return name[1:-1].replace('""', '"')
    return name


def sqlite_reference_violation(raw, table: str, records, violation: TimeIndexConstraintError):
    """Find the foreign key and value SQLite refused, as its enforcement looked them up.

    A write's foreign keys belong to the written table (ADR 0007): enforcement reads the
    referenced tables whatever the caller's grants, so this lookup does too, and it
    answers only which of the caller's own values is missing.
    """
    from metatables.api.backend.backends.adapters.sqlite_connection import bind_value
    from metatables.api.backend.backends.sqlite_access import GRANTS
    from metatables.contracts.constraint_names import postgresql_constraint_name

    def quoted(name):
        return '"' + name.replace('"', '""') + '"'

    raw.set_authorizer(None)
    try:
        grouped: dict[int, list] = {}
        for row in raw.execute(f"PRAGMA main.foreign_key_list({quoted(table)})"):
            grouped.setdefault(row[0], []).append(row)
        (ddl,) = raw.execute(
            "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone() or ("",)
        named = {
            tuple(_unquote(part) for part in columns.split(",")): _unquote(name)
            for name, columns in _SQLITE_FOREIGN_KEY.findall(ddl or "")
        }
        keys, targets = [], []
        for _, rows in sorted(grouped.items()):
            rows.sort(key=lambda row: row[1])
            parent, columns = rows[0][2], tuple(row[3] for row in rows)
            referenced = [row[4] for row in rows]
            if any(name is None for name in referenced):
                primary = sorted(
                    (row[5], row[1]) for row in raw.execute(f"PRAGMA main.table_info({quoted(parent)})")
                    if row[5]
                )
                referenced = [name for _, name in primary]
            keys.append((named.get(columns) or postgresql_constraint_name(table, columns, "fkey"), columns))
            targets.append((parent, referenced))

        def exists(position, value):
            parent, referenced = targets[position]
            where = " AND ".join(f"{quoted(name)} = ?" for name in referenced)
            statement = f"SELECT 1 FROM main.{quoted(parent)} WHERE {where} LIMIT 1"
            return raw.execute(statement, tuple(bind_value(item) for item in value)).fetchone() is not None

        return with_reference(violation, keys, missing_reference(keys, records, exists))
    finally:
        raw.set_authorizer(GRANTS.get(raw))


def sqlalchemy_reference_violation(connection, table, records, violation: TimeIndexConstraintError):
    """Find a refused foreign key's missing value through SQLAlchemy (MySQL, SQL Server).

    ``connection`` must see the referenced tables, and the refused write is undone.
    """
    import sqlalchemy as sa

    found = sa.inspect(connection).get_foreign_keys(table.name, schema=table.schema)
    if violation.constraint is not None:
        found = [key for key in found if key["name"] == violation.constraint] or found
    keys = [(key["name"], tuple(key["constrained_columns"])) for key in found]
    # A row may reference another row of its own chunk, which is no longer in the table.
    sent = [
        {tuple(record.get(name) for name in key["referred_columns"]) for record in records}
        if (key.get("referred_schema") or table.schema, key["referred_table"]) == (table.schema, table.name)
        else () for key in found
    ]

    def exists(position, value):
        if value in sent[position]:
            return True
        key = found[position]
        parent = sa.table(key["referred_table"], *(sa.column(n) for n in key["referred_columns"]),
                          schema=key.get("referred_schema") or table.schema)
        statement = sa.select(sa.literal(1)).select_from(parent).where(
            *(parent.c[name] == item for name, item in zip(key["referred_columns"], value))
        ).limit(1)
        return connection.execute(statement).first() is not None

    return with_reference(violation, keys, missing_reference(keys, records, exists))

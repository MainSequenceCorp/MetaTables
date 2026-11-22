"""Run application revisions written for PostgreSQL on the local SQLite runtime.

SQLite cannot alter columns or constraints in place. Inside the MetaTables
Alembic environment, those operations run through Alembic batch mode (copy the
table, then swap it in), so revisions need no SQLite-specific code. PostgreSQL
and other dialects keep Alembic's own implementations.
"""

from __future__ import annotations

import re

from alembic.operations import BatchOperations, Operations, ops
from alembic.operations.batch import BatchOperationsImpl
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    inspect,
    literal_column,
)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.types import UUID

AUTO_BATCH_OPTION = "metatables_sqlite_auto_batch"
# Set on connections where MetaTables issues BEGIN itself, so DDL rolls back too (#128).
TRANSACTIONAL_DDL_OPTION = "metatables_transactional_ddl"


@compiles(JSONB, "sqlite")
def _sqlite_jsonb(_type, _compiler, **_kw):
    # Applications declare PostgreSQL JSONB; the local runtime stores and
    # decodes it as JSON, so models and reflected columns compare equal.
    return "JSON"


@compiles(UUID, "sqlite")
def _sqlite_uuid(_type, _compiler, **_kw):
    # SQLite gives a column declared UUID numeric affinity, which turns a value of digits
    # into a float on insert. Store it as text, as SQLAlchemy's Uuid does (#135).
    return "CHAR(32)"


# Declared types that SQLite reflects as another type: UUID as NUMERIC, DOUBLE PRECISION
# as REAL. Read as that, every revision changed the column's type (#135).
_DECLARED_TYPES = {"UUID": UUID, "DOUBLE PRECISION": DOUBLE_PRECISION}


def preserve_columns(impl) -> None:
    """Make autogenerate and batch rebuilds keep a column's type and its values."""
    reflect = impl.autogen_column_reflect

    def column_reflect(inspector, table, column):
        reflect(inspector, table, column)
        quote = inspector.dialect.identifier_preparer.quote_identifier
        schema = f"{quote(table.schema)}." if table.schema not in (None, "public") else ""
        rows = inspector.bind.exec_driver_sql(f"PRAGMA {schema}table_info({quote(table.name)})")
        declared = {row[1]: str(row[2]).upper() for row in rows}.get(column["name"])
        if declared in _DECLARED_TYPES:
            column["type"] = _DECLARED_TYPES[declared]()

    impl.autogen_column_reflect = column_reflect
    # A rebuild copies each value as it is, and the new column's affinity converts what it
    # can without loss. CAST does not: it turns '2026-11-22' AS DATE into 2026 (#135).
    impl.cast_for_batch_migrate = lambda existing, existing_transfer, new_type: None


_PARKED = "__metatables_parked_"


def postgresql_constraint_name(table, columns, suffix):
    """The name PostgreSQL gives an unnamed constraint, truncated as it truncates."""
    table, columns = str(table), "_".join(map(str, columns))
    first, second = len(table), len(columns)
    while first + second > 63 - len(suffix) - 2:
        if first > second:
            first -= 1
        else:
            second -= 1
    return f"{table[:first]}_{columns[:second]}_{suffix}"


def unnamed_constraint_name(constraint, table=None):
    suffix = "fkey" if isinstance(constraint, ForeignKeyConstraint) else "key"
    table = table if table is not None else constraint.table
    return postgresql_constraint_name(table.name, [c.name for c in constraint.columns], suffix)


# For a rebuild: what SQLite left unnamed answers to the name PostgreSQL gave it.
_UNNAMED = {
    "fk": "%(postgresql_name)s",
    "uq": "%(postgresql_name)s",
    "postgresql_name": unnamed_constraint_name,
}


def _name_batch_constraints(batch, inspector, table, added, unconstrained):
    """Answer to PostgreSQL's names, and never let one constraint replace another.

    Alembic keeps a batch's constraints by name, so a second one of a name drops the first.
    """
    named, unnamed = set(), []
    for suffix, found, key in (
        ("fkey", inspector.get_foreign_keys(table), "constrained_columns"),
        ("key", inspector.get_unique_constraints(table), "column_names"),
    ):
        for item in found:
            if item["name"]:
                named.add(item["name"])
            else:
                unnamed.append((item[key], suffix))
    named.update(c["name"] for c in inspector.get_check_constraints(table) if c["name"])

    def numbered(columns, suffix, taken):
        number, name = 0, postgresql_constraint_name(table, columns, suffix)
        while name in taken:
            number += 1
            name = postgresql_constraint_name(table, columns, f"{suffix}{number}")
        return name

    defaults = [postgresql_constraint_name(table, *item) for item in unnamed]
    # Only when each default name means one constraint can one be dropped by it.
    distinct = len(set(defaults)) == len(defaults) and named.isdisjoint(defaults)
    if distinct and batch.naming_convention is None and (unconstrained - named) & set(defaults):
        batch.naming_convention = _UNNAMED
    taken = set(named)
    for item in unnamed:
        taken.add(numbered(*item, taken))
    taken -= unconstrained
    for constraint in added:
        if isinstance(constraint.name, str):
            if constraint.name in taken:
                raise ValueError(
                    f"Constraint {constraint.name} already exists on {table}. Drop it first."
                )
        elif isinstance(constraint, (ForeignKeyConstraint, UniqueConstraint)):
            suffix = "fkey" if isinstance(constraint, ForeignKeyConstraint) else "key"
            constraint.name = numbered([c.name for c in constraint.columns], suffix, taken)
        else:
            continue
        taken.add(str(constraint.name))


def _dependents(connection, table):
    return {
        (kind, name): sql
        for kind, name, sql in connection.exec_driver_sql(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE type IN ('index', 'trigger') AND sql IS NOT NULL AND tbl_name = ?",
            (table,),
        )
    }


def _after_column_changes(connection, table, dropped, renamed):
    """The table's dependents and checks as SQLite's own RENAME COLUMN rewrites them.

    SQLite resolves every name: a column from a type, a collation or another table's
    column. A dropped column takes a placeholder, which marks what uses it. The savepoint
    undoes it all.
    """
    quote = connection.dialect.identifier_preparer.quote_identifier
    present = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({quote(table)})")}
    changed = sorted((dropped | renamed.keys()) & present)
    parked = {column: f"{_PARKED}{number}" for number, column in enumerate(changed)}
    steps = list(parked.items())  # first out of each other's way, as names may be swapped
    steps += [(parked[old], new) for old, new in renamed.items() if old in parked and old not in dropped]
    connection.exec_driver_sql("SAVEPOINT metatables_rebuild")
    try:
        for old, new in steps:
            connection.exec_driver_sql(
                f"ALTER TABLE {quote(table)} RENAME COLUMN {quote(old)} TO {quote(new)}"
            )
        return _dependents(connection, table), inspect(connection).get_check_constraints(table)
    finally:
        connection.exec_driver_sql("ROLLBACK TO metatables_rebuild")
        connection.exec_driver_sql("RELEASE metatables_rebuild")


def _keeping_dependents(flush):
    def run(batch):
        migration = batch.operations.migration_context
        if (
            migration.as_sql
            or not migration.opts.get(AUTO_BATCH_OPTION)
            or batch.schema not in (None, "public", "main")
            or not batch._should_recreate()
        ):
            return flush(batch)
        connection, table = migration.connection, batch.table_name
        replaced, dropped, retyped, renamed = set(), set(), set(), {}
        unconstrained, added = set(), []
        for operation, arguments, options in batch.batch:
            if operation in ("create_index", "drop_index"):
                replaced.add(arguments[0].name)
            elif operation == "drop_constraint":
                unconstrained.add(arguments[0].name)
            elif operation == "add_constraint":
                added.append(arguments[0])
            elif operation == "drop_column":
                dropped.add(arguments[1].name)
            elif operation == "alter_column":
                if options.get("name"):
                    renamed[arguments[1]] = options["name"]
                if options.get("type_") is not None:
                    retyped.add(arguments[1])
        inspector = inspect(connection)
        if added or unconstrained:
            _name_batch_constraints(batch, inspector, table, added, unconstrained)
        originals = _dependents(connection, table)
        original_checks = inspector.get_check_constraints(table)
        kept, checks = originals, original_checks
        if (dropped or renamed) and (originals or original_checks):
            kept, checks = _after_column_changes(connection, table, dropped, renamed)
        for (kind, name), sql in kept.items():
            if kind == "trigger" and _PARKED in sql:
                raise RuntimeError(
                    f"Trigger {name} uses a column this revision drops from {table}. "
                    "Drop or rewrite the trigger first."
                )

        # Reflection loses expressions, DESC, collations, a predicate's later lines and
        # triggers (#135). So the rebuild creates no index itself: each comes back from its
        # SQL, and what uses a dropped column goes with it, as on PostgreSQL.
        reflected = {index["name"] for index in inspector.get_indexes(table)}
        superseded = [
            ("drop_index", (Index(name),), {})
            for kind, name in kept
            if kind == "index" and name in reflected - replaced
        ]
        restated = any(isinstance(item, CheckConstraint) for item in batch.table_args)
        for original, check in zip(original_checks, checks):
            name, text = check["name"], check["sqltext"]
            if name:
                if name in unconstrained or text == original["sqltext"]:
                    continue
                superseded.append(("drop_constraint", (CheckConstraint("", name=name),), {}))
            elif restated:
                continue
            else:
                # Alembic leaves unnamed checks out, unable to tell one that a Boolean or Enum
                # type made (column IN (...)). Only that one goes, with its type.
                of_type = re.match(r"\W*(\w+)\W+IN\s*\(", original["sqltext"], re.I)
                if of_type and of_type[1] in retyped:
                    continue
            if _PARKED not in text:
                batch.table_args = (
                    *batch.table_args,
                    CheckConstraint(literal_column(text), name=name),
                )
        batch.batch[:0] = superseded
        flush(batch)
        quote = connection.dialect.identifier_preparer.quote_identifier
        for (kind, name), sql in kept.items():
            if kind == "index" and (name in replaced or _PARKED in sql):
                continue
            connection.exec_driver_sql(f"DROP {kind.upper()} IF EXISTS {quote(name)}")
            connection.exec_driver_sql(sql)

    return run


BatchOperationsImpl.flush = _keeping_dependents(BatchOperationsImpl.flush)


def _table(operation):
    if isinstance(operation, ops.CreateForeignKeyOp):
        return operation.source_table, operation.kw.get("source_schema")
    return operation.table_name, operation.schema


def _batched(default):
    def run(operations, operation):
        if (
            isinstance(operations, BatchOperations)
            or not operations.migration_context.opts.get(AUTO_BATCH_OPTION)
        ):
            return default(operations, operation)
        connection = operations.migration_context.connection
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar():
            # Rebuilding a parent table with enforcement on deletes or rejects
            # its children; the environment checks every key after migrating.
            raise RuntimeError("SQLite batch migrations require foreign_keys=OFF.")
        name, schema = _table(operation)
        with operations.batch_alter_table(name, schema=None if schema == "public" else schema) as batch:
            batch.invoke(operation)

    return run


def _partial_index(default):
    def run(operations, operation):
        # Portable predicates such as "status = 'active'" keep the index partial.
        if operations.migration_context.opts.get(AUTO_BATCH_OPTION):
            kw = operation.kw
            if "postgresql_where" in kw and "sqlite_where" not in kw:
                kw["sqlite_where"] = kw["postgresql_where"]
        return default(operations, operation)

    return run


for _operation in (
    ops.AlterColumnOp,
    ops.AddColumnOp,
    ops.DropColumnOp,
    ops.AddConstraintOp,
    ops.DropConstraintOp,
):
    Operations._to_impl.dispatch_for(_operation, qualifier="sqlite")(
        _batched(Operations._to_impl.dispatch(_operation))
    )
Operations._to_impl.dispatch_for(ops.CreateIndexOp, qualifier="sqlite")(
    _partial_index(Operations._to_impl.dispatch(ops.CreateIndexOp))
)


def check_foreign_keys(connection) -> None:
    """Fail the migration transaction when a revision left a dangling key."""
    violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if violations:
        tables = sorted({str(row[0]) for row in violations})
        raise RuntimeError(f"Migration left foreign-key violations in: {', '.join(tables)}.")

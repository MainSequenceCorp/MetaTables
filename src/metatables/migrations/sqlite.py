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


_LITERAL_OR_NAME = re.compile(r"'(?:[^']|'')*'|(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|\w+)(?!\s*\()")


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


def _follow_renames(sql, renamed, quote):
    """``sql`` with renamed columns followed, and the names it uses."""
    names = set()

    def follow(match):
        word = match[0]
        if word.startswith("'"):
            return word
        column = word.strip('"`[]')
        names.add(column)
        return quote(renamed[column]) if column in renamed else word

    return _LITERAL_OR_NAME.sub(follow, sql), names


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
        connection = migration.connection
        kept = connection.exec_driver_sql(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE type IN ('index', 'trigger') AND sql IS NOT NULL AND tbl_name = ?",
            (batch.table_name,),
        ).all()
        replaced, dropped, retyped, renamed = set(), set(), set(), {}
        unconstrained = set()
        for operation, arguments, options in batch.batch:
            if operation in ("create_index", "drop_index"):
                replaced.add(arguments[0].name)
            elif operation == "drop_constraint":
                unconstrained.add(arguments[0].name)
                if batch.naming_convention is None and arguments[0].name:
                    batch.naming_convention = _UNNAMED
            elif operation == "add_constraint":
                constraint = arguments[0]
                if not isinstance(constraint.name, str) and isinstance(
                    constraint, (ForeignKeyConstraint, UniqueConstraint)
                ):
                    constraint.name = unnamed_constraint_name(constraint)
            elif operation == "drop_column":
                dropped.add(arguments[1].name)
            elif operation == "alter_column":
                if options.get("name"):
                    renamed[arguments[1]] = options["name"]
                if options.get("type_") is not None:
                    retyped.add(arguments[1])
        quote = connection.dialect.identifier_preparer.quote_identifier
        inspector = inspect(connection)
        if dropped:
            # PostgreSQL drops a check or index that uses a dropped column along with it.
            gone = []
            for check in inspector.get_check_constraints(batch.table_name):
                name = check["name"]
                if name and name not in unconstrained:
                    if _follow_renames(check["sqltext"], {}, quote)[1] & dropped:
                        gone.append(("drop_constraint", (CheckConstraint("", name=name),), {}))
            reflected = {index["name"] for index in inspector.get_indexes(batch.table_name)}
            for kind, name, sql in kept:
                if kind == "index" and name in reflected - replaced:
                    if _follow_renames(sql[sql.find("(") :], {}, quote)[1] & dropped:
                        gone.append(("drop_index", (Index(name),), {}))
                        replaced.add(name)
            batch.batch[:0] = gone
        # Alembic leaves unnamed checks out of a rebuild, unable to tell one that a Boolean or
        # Enum type made (column IN (...)). Only that one goes, with its type (#135).
        if not any(isinstance(item, CheckConstraint) for item in batch.table_args):
            for check in inspector.get_check_constraints(batch.table_name):
                if check["name"]:
                    continue
                body, names = _follow_renames(check["sqltext"], renamed, quote)
                of_its_type = names & retyped and re.match(r"\W*\w+\W+IN\s*\(", check["sqltext"], re.I)
                if not (names & dropped or of_its_type):
                    batch.table_args = (*batch.table_args, CheckConstraint(literal_column(body)))
        flush(batch)
        for kind, name, sql in kept:
            if kind == "index" and name in replaced:
                continue
            start = sql.find("(") if kind == "index" else sql.upper().find(" ON ")
            body, names = _follow_renames(sql[start:], renamed, quote)
            if kind == "index" and names & dropped:
                continue  # It goes with its column, as on PostgreSQL.
            # Reflection loses expressions, DESC, collations, a predicate's later lines and
            # triggers; what it created in their place would be another index (#135).
            connection.exec_driver_sql(f"DROP {kind.upper()} IF EXISTS {quote(name)}")
            connection.exec_driver_sql(sql[:start] + body)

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

"""Run application revisions written for PostgreSQL on the local SQLite runtime.

SQLite cannot alter columns or constraints in place. Inside the MetaTables
Alembic environment, those operations run through Alembic batch mode (copy the
table, then swap it in), so revisions need no SQLite-specific code. PostgreSQL
and other dialects keep Alembic's own implementations.
"""

from __future__ import annotations

from alembic.operations import BatchOperations, Operations, ops
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

AUTO_BATCH_OPTION = "metatables_sqlite_auto_batch"
# Set on connections where MetaTables issues BEGIN itself, so DDL rolls back too (#128).
TRANSACTIONAL_DDL_OPTION = "metatables_transactional_ddl"


@compiles(JSONB, "sqlite")
def _sqlite_jsonb(_type, _compiler, **_kw):
    # Applications declare PostgreSQL JSONB; the local runtime stores and
    # decodes it as JSON, so models and reflected columns compare equal.
    return "JSON"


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

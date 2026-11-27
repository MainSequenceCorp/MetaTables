"""A run's execution id is ``execution_uid``; ``trace_id`` is its platform trace (ADR 0034).

The column that held the runner's execution UUID under the name ``trace_id`` is renamed
``execution_uid``. A new ``trace_id`` holds the platform trace of the request that
started the run or opened the invocation; history has none.

Revision ID: 0020_run_trace_ids
Revises: 0019_invocation_node_runner
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0020_run_trace_ids"
down_revision = "0019_invocation_node_runner"
branch_labels = None
depends_on = None

TABLES = ("update_run", "update_invocation")


def upgrade():
    for table in TABLES:
        # Two batches: one batch cannot rename a column and add another of its old name.
        with op.batch_alter_table(table) as batch:
            batch.alter_column("trace_id", new_column_name="execution_uid",
                               existing_type=catalog_string(255), existing_nullable=True)
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("trace_id", catalog_string(32), nullable=True))
        op.create_index(f"ix_{table}_trace", table, ["trace_id"])


def downgrade():
    for table in TABLES:
        op.drop_index(f"ix_{table}_trace", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_column("trace_id")
        with op.batch_alter_table(table) as batch:
            batch.alter_column("execution_uid", new_column_name="trace_id",
                               existing_type=catalog_string(255), existing_nullable=True)

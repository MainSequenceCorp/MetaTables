"""Durable catalog-side journal for separately committed physical operations.

Revision ID: 0006_physical_ops
Revises: 0005_labels
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_physical_ops"
down_revision: Union[str, None] = "0005_labels"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "physical_operation",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("organization_uid", sa.Uuid(), nullable=False),
        sa.Column("environment_uid", sa.Uuid(), nullable=False),
        sa.Column("data_source_uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=True),
        sa.Column("operation_kind", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("safe_error_code", sa.String(length=100), nullable=True),
        sa.Column("requested_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "operation_kind IN ('create_table', 'drop_table', 'clear_table', 'schema_migration')",
            name="ck_physical_operation_kind",
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'running', 'applied', 'failed', 'reconciliation_required')",
            name="ck_physical_operation_status",
        ),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "organization_uid",
            "environment_uid",
            "idempotency_key",
            name="uq_physical_operation_idempotency",
        ),
    )
    op.create_index(
        "ix_physical_operation_table",
        "physical_operation",
        ["meta_table_uid", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_physical_operation_status",
        "physical_operation",
        ["status", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError("Physical operation journal downgrade would discard recovery state")

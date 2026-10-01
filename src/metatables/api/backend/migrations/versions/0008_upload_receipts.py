"""Durable upload outcomes, retained independently of deleted tables."""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0008_upload_receipts"
down_revision = "0007_external_relation_names"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "upload_receipt",
        sa.Column("key", sa.Uuid(), primary_key=True),
        *[sa.Column(name, sa.Uuid(), nullable=False) for name in
          ("operation_uid", "actor_uid", "source_uid", "table_uid", "update_uid")],
        sa.Column("digest", catalog_string(64), nullable=False),
        sa.Column("overwrite", sa.Boolean(), nullable=False),
        sa.Column("status", catalog_string(32), nullable=False),
        sa.Column("attempt_uid", sa.Uuid(), nullable=False),
        sa.Column("reconciliation_note", catalog_string(1000)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_upload_receipt_operation_uid", "upload_receipt", ["operation_uid"])


def downgrade():
    raise RuntimeError("This migration is irreversible: upload keys must remain reserved; restore the catalog backup instead.")

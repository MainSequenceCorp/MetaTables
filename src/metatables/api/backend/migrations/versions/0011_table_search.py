"""Per-table search documents and their vectors (ADR 0018).

Revision 0022 drops both tables (ADR 0038); the documents are no longer built here.
"""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0011_table_search"
down_revision = "0010_cascade_targets"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "meta_table_search_document",
        sa.Column("meta_table_uid", sa.Uuid(), sa.ForeignKey("meta_table.uid", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("document", catalog_text(), nullable=False),
        sa.Column("document_hash", catalog_string(64), nullable=False),
        sa.Column("vector_model", catalog_string(128)),
        sa.Column("vector_document_hash", catalog_string(64)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "meta_table_search_vector",
        sa.Column("meta_table_uid", sa.Uuid(), sa.ForeignKey("meta_table.uid", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("chunk", sa.Integer(), primary_key=True),
        sa.Column("model", catalog_string(128), nullable=False),
        sa.Column("document_hash", catalog_string(64), nullable=False),
        sa.Column("vector", sa.LargeBinary(), nullable=False),
    )


def downgrade():
    op.drop_table("meta_table_search_vector")
    op.drop_table("meta_table_search_document")

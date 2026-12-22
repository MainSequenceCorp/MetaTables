"""MetaTables has no search of its own (ADR 0038): drop the search tables.

Revision ID: 0022_drop_table_search
Revises: 0021_owning_branch
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0022_drop_table_search"
down_revision = "0021_owning_branch"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("meta_table_search_vector")
    op.drop_table("meta_table_search_document")


def downgrade():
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

"""Per-table search documents and their vectors (ADR 0018)."""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0011_table_search"
down_revision = "0010_cascade_targets"
branch_labels = None
depends_on = None


def upgrade():
    document = op.create_table(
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
    # Existing tables become searchable at once; their vectors follow in the API.
    from datetime import datetime, timezone

    from metatables.api.backend.persistence.models import MetaTable
    from metatables.api.backend.search.documents import build_documents, document_hash

    connection = op.get_bind()
    now = datetime.now(timezone.utc)
    table_uids = list(connection.execute(sa.select(MetaTable.uid)).scalars())
    rows = [dict(meta_table_uid=uid, document=text, document_hash=document_hash(text), updated_at=now)
            for uid, text in build_documents(connection, table_uids).items()]
    if rows:
        op.bulk_insert(document, rows)


def downgrade():
    op.drop_table("meta_table_search_vector")
    op.drop_table("meta_table_search_document")

"""A table keeps the concept and example queries its model declares (ADR 0041).

``ontology_sent`` is what MetaTables last put into Auto Ontology for the table.

Revision ID: 0023_table_concepts
Revises: 0022_drop_table_search
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0023_table_concepts"
down_revision = "0022_drop_table_search"
branch_labels = None
depends_on = None


def upgrade():
    # No batch: one rebuilds the table on SQLite, and its partial index would be lost.
    op.add_column("meta_table", sa.Column("concept_name", catalog_string(255), nullable=True))
    op.add_column("meta_table", sa.Column("example_queries", sa.JSON(), nullable=True))
    op.add_column("meta_table", sa.Column("ontology_sent", sa.JSON(), nullable=True))


def downgrade():
    for name in ("ontology_sent", "example_queries", "concept_name"):
        op.drop_column("meta_table", name)

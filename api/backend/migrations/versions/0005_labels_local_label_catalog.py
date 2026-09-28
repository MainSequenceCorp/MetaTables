"""Local Organization labels for MetaTables and update nodes.

Revision ID: 0005_labels
Revises: 0004_namespace_grants
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_labels"
down_revision: Union[str, None] = "0004_namespace_grants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("organization_uid", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("color", sa.String(length=16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(name) > 0", name="ck_label_name_nonempty"),
        sa.CheckConstraint("length(slug) > 0", name="ck_label_slug_nonempty"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("organization_uid", "name", name="uq_label_organization_name"),
        sa.UniqueConstraint("organization_uid", "slug", name="uq_label_organization_slug"),
    )
    op.create_table(
        "meta_table_label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("label_uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["label_uid"], ["label.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("label_uid", "meta_table_uid", name="uq_metatable_label_once"),
    )
    op.create_index(
        "ix_metatable_label_table", "meta_table_label", ["meta_table_uid"], unique=False
    )
    op.create_table(
        "update_node_label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("label_uid", sa.Uuid(), nullable=False),
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["label_uid"], ["label.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("label_uid", "update_uid", name="uq_update_node_label_once"),
    )
    op.create_index(
        "ix_update_node_label_update", "update_node_label", ["update_uid"], unique=False
    )


def downgrade() -> None:
    raise RuntimeError("Label catalog downgrade would discard labeling records")

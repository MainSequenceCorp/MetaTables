"""Namespace grants and materialized additive table copies.

Revision ID: 0004_namespace_grants
Revises: 0003_grants
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_namespace_grants"
down_revision: Union[str, None] = "0003_grants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "namespace_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("namespace_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", sa.String(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_namespace_grant_principal_kind"
        ),
        sa.CheckConstraint("NOT can_edit OR can_view", name="ck_namespace_grant_edit_implies_view"),
        sa.ForeignKeyConstraint(["namespace_uid"], ["namespace.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_namespace_grant_principal",
        ),
    )
    op.create_index(
        "ix_namespace_grant_principal",
        "namespace_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_table(
        "meta_table_inherited_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("source_namespace_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", sa.String(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')",
            name="ck_metatable_inherited_grant_principal_kind",
        ),
        sa.CheckConstraint(
            "NOT can_edit OR can_view", name="ck_metatable_inherited_grant_edit_implies_view"
        ),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "meta_table_uid",
            "source_namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_inherited_grant_source_principal",
        ),
    )
    op.create_index(
        "ix_metatable_inherited_grant_principal",
        "meta_table_inherited_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_index(
        "ix_metatable_inherited_grant_table",
        "meta_table_inherited_grant",
        ["meta_table_uid"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError("Namespace grant downgrade would discard permission records")

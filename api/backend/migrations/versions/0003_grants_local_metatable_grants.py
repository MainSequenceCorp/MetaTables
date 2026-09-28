"""Application-owned UID-based MetaTable grants.

Revision ID: 0003_grants
Revises: 0002_updates
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_grants"
down_revision: Union[str, None] = "0002_updates"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "meta_table_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", sa.String(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_metatable_grant_principal_kind"
        ),
        sa.CheckConstraint("NOT can_edit OR can_view", name="ck_metatable_grant_edit_implies_view"),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "meta_table_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_grant_principal",
        ),
    )
    op.create_index(
        "ix_metatable_grant_principal",
        "meta_table_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_index(
        "ix_metatable_grant_table", "meta_table_grant", ["meta_table_uid"], unique=False
    )


def downgrade() -> None:
    raise RuntimeError("Grant catalog downgrade would discard permission records")

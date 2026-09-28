"""Application-owned Organization and Team membership.

Revision ID: 0008_local_actor_membership
Revises: 0007_backend_reservation
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_local_actor_membership"
down_revision: Union[str, None] = "0007_backend_reservation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "organization_member",
        sa.Column("organization_uid", sa.Uuid(), nullable=False),
        sa.Column("user_uid", sa.Uuid(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("organization_uid", "user_uid"),
    )
    op.create_table(
        "application_team",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("organization_uid", sa.Uuid(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("uid"),
    )
    op.create_index(
        "ix_application_team_organization", "application_team", ["organization_uid"]
    )
    op.create_table(
        "application_team_member",
        sa.Column("team_uid", sa.Uuid(), nullable=False),
        sa.Column("user_uid", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["team_uid"], ["application_team.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_uid", "user_uid"),
    )
    op.create_index(
        "ix_application_team_member_user", "application_team_member", ["user_uid"]
    )


def downgrade() -> None:
    raise RuntimeError("Actor membership downgrade would discard permission records")

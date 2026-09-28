"""Persist the run that owns the active update execution.

Revision ID: 0009_execution_run_identity
Revises: 0008_local_actor_membership
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_execution_run_identity"
down_revision: Union[str, None] = "0008_local_actor_membership"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("update_details", sa.Column("execution_run_uid", sa.Uuid(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("Execution run identity downgrade would discard active state")

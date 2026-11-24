"""An invocation names the user that may run its nodes in Job runs (ADR 0032).

Revision ID: 0019_invocation_node_runner
Revises: 0018_update_invocations
"""
import sqlalchemy as sa
from alembic import op

revision = "0019_invocation_node_runner"
down_revision = "0018_update_invocations"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("update_invocation") as batch:
        batch.add_column(sa.Column("node_runner_user_uid", sa.Uuid(), nullable=True))


def downgrade():
    with op.batch_alter_table("update_invocation") as batch:
        batch.drop_column("node_runner_user_uid")

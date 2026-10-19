"""Record the workload that created each namespace (ADR 0024).

Revision ID: 0015_namespace_creator
Revises: 0014_access_roles
"""
import sqlalchemy as sa
from alembic import op

revision = "0015_namespace_creator"
down_revision = "0014_access_roles"
branch_labels = None
depends_on = None


def upgrade():
    # Existing namespaces were created by people or admins; their owners manage them.
    with op.batch_alter_table("namespace") as batch:
        batch.add_column(sa.Column("created_by_workload_uid", sa.Uuid(), nullable=True))


def downgrade():
    with op.batch_alter_table("namespace") as batch:
        batch.drop_column("created_by_workload_uid")

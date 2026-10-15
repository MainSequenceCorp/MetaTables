"""Record the last full security check, now a daily Job instead of a deployment step (ADR 0023)."""

import sqlalchemy as sa
from alembic import op

revision = "0013_security_check"
down_revision = "0012_table_creator"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("sql_security_state") as batch:
        batch.add_column(sa.Column("last_check", sa.JSON, nullable=True))


def downgrade():
    with op.batch_alter_table("sql_security_state") as batch:
        batch.drop_column("last_check")

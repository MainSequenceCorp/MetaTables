"""Record cascade targets so write grants follow foreign-key actions (ADR 0007)."""

import sqlalchemy as sa
from alembic import op

revision = "0010_cascade_targets"
down_revision = "0009_timescale_policies"
branch_labels = None
depends_on = None


def upgrade():
    # Cascading foreign keys were rejected before, so existing policies have none.
    with op.batch_alter_table("sql_table_policy") as batch:
        batch.add_column(sa.Column("cascade_targets", sa.JSON, nullable=True))


def downgrade():
    with op.batch_alter_table("sql_table_policy") as batch:
        batch.drop_column("cascade_targets")

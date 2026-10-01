"""Store capture references on runs; log bodies remain outside the database."""

import sqlalchemy as sa
from alembic import op

revision = "0003_run_log_capture"
down_revision = "0002_security_model"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("update_run", sa.Column("log_capture", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("update_run", "log_capture")

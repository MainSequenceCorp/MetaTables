"""Attach historical graphs and idempotent admission to existing update runs."""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0004_historical_run_graphs"
down_revision = "0003_run_log_capture"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("update_run", sa.Column("root_run_uid", sa.Uuid(), nullable=True))
    op.add_column("update_run", sa.Column("admission_uid", sa.Uuid(), nullable=True))
    op.add_column("update_run", sa.Column("admission_fingerprint", catalog_string(64), nullable=True))
    op.create_index("ix_update_run_root", "update_run", ["root_run_uid"])
    op.create_index("ix_update_run_admission", "update_run", ["admission_uid"], unique=True)
    op.create_table(
        "update_run_graph",
        sa.Column("root_run_uid", sa.Uuid(), sa.ForeignKey("update_run.uid", ondelete="CASCADE"), primary_key=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("node_states", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("update_run_graph")
    op.drop_index("ix_update_run_admission", table_name="update_run")
    op.drop_index("ix_update_run_root", table_name="update_run")
    for column in ("admission_fingerprint", "admission_uid", "root_run_uid"):
        op.drop_column("update_run", column)

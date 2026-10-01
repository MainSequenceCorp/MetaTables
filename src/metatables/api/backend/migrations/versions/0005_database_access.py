"""Restricted SQL identities and initialization-time object policies."""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0005_database_access"
down_revision = "0004_historical_run_graphs"
branch_labels = None
depends_on = None


def upgrade():
    state = op.create_table(
        "sql_security_state",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("ready", sa.Boolean, nullable=False),
        sa.Column("pending", sa.Boolean, nullable=False),
        sa.Column("manifest", sa.JSON, nullable=False),
    )
    op.bulk_insert(state, [dict(id=1, ready=False, pending=True, manifest={})])
    op.create_table(
        "sql_principal",
        sa.Column("user_uid", sa.Uuid(), primary_key=True),
        sa.Column("teams", sa.JSON, nullable=False),
        sa.Column("credential_revision", catalog_string(64), nullable=False),
    )
    op.create_table(
        "sql_table_policy",
        sa.Column("table_uid", sa.Uuid(), primary_key=True),
        sa.Column("schema_name", catalog_string(255), nullable=True),
        sa.Column("table_name", catalog_string(255), nullable=False),
        sa.Column("writable", sa.Boolean, nullable=False),
    )


def downgrade():
    for table in ("sql_table_policy", "sql_principal", "sql_security_state"):
        op.drop_table(table)

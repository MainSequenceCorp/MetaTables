"""Register application-owned DataSources without platform ownership fields."""

import sqlalchemy as sa
from alembic import op

revision = "0012_data_source_registry"
down_revision = "0011_remove_environment"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "data_source",
        sa.Column("uid", sa.Uuid(), primary_key=True),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False),
        sa.Column("class_type", sa.String(32), nullable=False),
        sa.Column("configuration", sa.JSON(), nullable=False),
        sa.Column("storage_access_mode", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("class_type IN ('sqlite', 'postgresql', 'timescale_db')", name="ck_source_engine"),
        sa.CheckConstraint("storage_access_mode IN ('read_write', 'read_only', 'disabled')", name="ck_source_access"),
    )
    op.create_index("uq_source_default", "data_source", ["is_default"], unique=True,
                    postgresql_where=sa.text("is_default = true"), sqlite_where=sa.text("is_default = 1"))


def downgrade():
    op.drop_table("data_source")

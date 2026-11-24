"""Add a second output of the prices without changing existing tutorial tables.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "metatables_market_tutorial__moving_average",
        sa.Column("time_index", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("average_close", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(
            ["symbol"],
            ["metatables_market_tutorial__asset.symbol"],
            name=op.f("fk__metatables_market_tutorial__moving_average__symb_fe73fced98"),
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "uix__metatables_market_tutorial__moving_average__tim_a8647f0d5a",
        "metatables_market_tutorial__moving_average",
        ["time_index", "symbol"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "uix__metatables_market_tutorial__moving_average__tim_a8647f0d5a",
        table_name="metatables_market_tutorial__moving_average",
    )
    op.drop_table("metatables_market_tutorial__moving_average")

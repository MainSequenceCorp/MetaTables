"""create market tutorial tables

Revision ID: 0001
Revises: none
Create Date: 2026-09-28 11:46:11.200461

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "metatables_market_tutorial"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "asset",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.PrimaryKeyConstraint("uid", name=op.f("pk__metatables_market_tutorial__asset")),
        sa.UniqueConstraint("symbol", name=op.f("uq__metatables_market_tutorial__asset__symbol")),
        schema=SCHEMA,
    )
    op.create_table(
        "daily_close",
        sa.Column("time_index", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("adjusted_close", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(
            ["symbol"],
            [f"{SCHEMA}.asset.symbol"],
            name=op.f("fk__metatables_market_tutorial__daily_close__symbol_13c68c75b3"),
            ondelete="RESTRICT",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "uix__metatables_market_tutorial__daily_close__time_i_218669786c",
        "daily_close",
        ["time_index", "symbol"],
        unique=True,
        schema=SCHEMA,
    )
    op.create_table(
        "daily_return",
        sa.Column("time_index", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("daily_return", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(
            ["symbol"],
            [f"{SCHEMA}.asset.symbol"],
            name=op.f("fk__metatables_market_tutorial__daily_return__symbol_8076075a35"),
            ondelete="RESTRICT",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "uix__metatables_market_tutorial__daily_return__time_0febe40688",
        "daily_return",
        ["time_index", "symbol"],
        unique=True,
        schema=SCHEMA,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "uix__metatables_market_tutorial__daily_return__time_0febe40688",
        table_name="daily_return",
        schema=SCHEMA,
    )
    op.drop_table("daily_return", schema=SCHEMA)
    op.drop_index(
        "uix__metatables_market_tutorial__daily_close__time_i_218669786c",
        table_name="daily_close",
        schema=SCHEMA,
    )
    op.drop_table("daily_close", schema=SCHEMA)
    op.drop_table("asset", schema=SCHEMA)

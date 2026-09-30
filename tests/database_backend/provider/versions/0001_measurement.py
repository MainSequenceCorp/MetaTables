import sqlalchemy as sa
from alembic import op

revision = "contract_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "contract_measurement",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("value", sa.String(32), nullable=False),
    )


def downgrade():
    op.drop_table("contract_measurement")

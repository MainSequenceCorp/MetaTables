"""Create the note table."""

import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'metatables_local_example__note',
        sa.Column('key', sa.String(64), nullable=False),
        sa.Column('message', sa.String(200), nullable=False),
        sa.PrimaryKeyConstraint('key', name=op.f('pk__metatables_local_example__note')),
    )


def downgrade():
    op.drop_table('metatables_local_example__note')

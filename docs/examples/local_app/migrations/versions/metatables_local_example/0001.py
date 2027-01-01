"""Create the note table."""

import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'note',
        sa.Column('key', sa.String(64), nullable=False),
        sa.Column('message', sa.String(200), nullable=False),
        sa.PrimaryKeyConstraint('key', name=op.f('pk__metatables_local_example__note')),
        schema='metatables_local_example',
    )


def downgrade():
    op.drop_table('note', schema='metatables_local_example')

"""Local encrypted credentials and persistent catalog identity."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, credential_text

revision = "0006_local_credentials"
down_revision = "0005_database_access"
branch_labels = None
depends_on = None


def upgrade():
    vault = op.create_table("credential_vault",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("catalog_uid", sa.Uuid(), nullable=False),
        sa.Column("active_key_id", catalog_string(64), nullable=True),
        sa.Column("key_checks", sa.JSON, nullable=False))
    op.bulk_insert(vault, [dict(id=1, catalog_uid=uuid4(), active_key_id=None, key_checks={})])
    op.create_table("credential",
        sa.Column("uid", sa.Uuid(), primary_key=True),
        sa.Column("purpose", catalog_string(32), nullable=False),
        sa.Column("key_id", catalog_string(64), nullable=False),
        sa.Column("format_version", sa.Integer, nullable=False),
        sa.Column("nonce", catalog_string(32), nullable=False),
        sa.Column("ciphertext", credential_text(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))


def downgrade():
    op.drop_table("credential")
    op.drop_table("credential_vault")

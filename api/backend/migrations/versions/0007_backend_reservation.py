"""Permit backend-managed tables to remain reserved until physical DDL commits.

Revision ID: 0007_backend_reservation
Revises: 0006_physical_ops
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0007_backend_reservation"
down_revision: Union[str, None] = "0006_physical_ops"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("meta_table") as batch:
        batch.drop_constraint("ck_metatable_reserved_requires_alembic", type_="check")
        batch.create_check_constraint(
            "ck_metatable_reserved_requires_platform_management",
            "provisioning_status <> 'reserved' OR "
            "(management_mode = 'platform_managed' AND "
            "schema_management_mode IN ('backend_managed', 'alembic_managed'))",
        )


def downgrade() -> None:
    raise RuntimeError("Backend-managed reservation downgrade could invalidate active catalog rows")

"""Journal TimescaleDB policy changes; one partitioning switch (ADR 0015)."""

import sqlalchemy as sa
from alembic import op

revision = "0009_timescale_policies"
down_revision = "0008_upload_receipts"
branch_labels = None
depends_on = None

KINDS = "'create_table', 'drop_table', 'clear_table', 'schema_migration'"


def upgrade():
    with op.batch_alter_table("physical_operation") as batch:
        batch.drop_constraint("ck_physical_operation_kind", type_="check")
        batch.create_check_constraint(
            "ck_physical_operation_kind", f"operation_kind IN ({KINDS}, 'timescale_policy')"
        )
    with op.batch_alter_table("time_index_table") as batch:
        batch.drop_column("partition_strategy")
    # partitioning.strategy is the only switch; drop the duplicate Timescale hint.
    layouts = sa.table(
        "time_index_table",
        sa.column("meta_table_uid", sa.Uuid()),
        sa.column("storage_layout", sa.JSON()),
    )
    connection = op.get_bind()
    rows = connection.execute(sa.select(layouts.c.meta_table_uid, layouts.c.storage_layout)).all()
    for uid, layout in rows:
        hints = layout.get("backend_hints") if isinstance(layout, dict) else None
        if isinstance(hints, dict) and "timescale" in hints:
            hints.pop("timescale")
            connection.execute(
                layouts.update().where(layouts.c.meta_table_uid == uid).values(storage_layout=layout)
            )


def downgrade():
    raise RuntimeError(
        "This migration is irreversible: restore the catalog backup to recover partition_strategy."
    )

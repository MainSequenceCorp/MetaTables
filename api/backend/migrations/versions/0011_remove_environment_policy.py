"""Use catalog identities and per-table protection without platform scope.

Revision ID: 0011_remove_environment
Revises: 0010_remove_organization
"""

import sqlalchemy as sa
from alembic import context, op

revision = "0011_remove_environment"
down_revision = "0010_remove_organization"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Catalog scope removal requires an online collision preflight")
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and connection.exec_driver_sql(
        "PRAGMA foreign_keys"
    ).scalar():
        raise RuntimeError("Run catalog migrations through the catalog migration connection")
    metadata = sa.MetaData()
    tables = {
        name: sa.Table(name, metadata, autoload_with=connection)
        for name in ("namespace", "meta_table", "physical_operation", "environment_policy")
    }
    for name, field in (
        ("namespace", "name"),
        ("meta_table", "identifier"),
        ("physical_operation", "idempotency_key"),
    ):
        column = tables[name].c[field]
        query = sa.select(sa.literal(1)).select_from(tables[name])
        if field == "identifier":
            query = query.where(column.is_not(None), column != "")
        if connection.execute(query.group_by(column).having(sa.func.count() > 1).limit(1)).first():
            raise RuntimeError(
                f"Resolve duplicate {name} keys ({field}) before upgrading; "
                "no catalog rows have been changed"
            )

    # Preserve every table's effective protection before dropping its policy.
    table, policy = tables["meta_table"], tables["environment_policy"]
    connection.execute(
        table.update()
        .where(table.c.environment_uid.in_(
            sa.select(policy.c.environment_uid).where(policy.c.protect_meta_tables_from_deletion.is_(True))
        ))
        .values(protect_from_deletion=True)
    )
    with op.batch_alter_table("namespace") as batch:
        batch.drop_constraint("uq_namespace_environment_name", type_="unique")
        batch.drop_column("environment_uid")
        batch.create_unique_constraint("uq_namespace_name", ["name"])
    with op.batch_alter_table("meta_table") as batch:
        batch.drop_index("ix_metatable_environment")
        batch.drop_index("uq_metatable_environment_identifier")
        batch.drop_column("environment_uid")
        batch.create_index(
            "uq_metatable_identifier", ["identifier"], unique=True,
            postgresql_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
            sqlite_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
        )
    with op.batch_alter_table("physical_operation") as batch:
        batch.drop_constraint("uq_physical_operation_idempotency", type_="unique")
        batch.drop_column("environment_uid")
        batch.create_unique_constraint("uq_physical_operation_idempotency", ["idempotency_key"])
    with op.batch_alter_table("update_node") as batch:
        batch.drop_index("ix_update_node_environment")
        batch.drop_column("environment_uid")
    op.drop_table("environment_policy")


def downgrade() -> None:
    raise RuntimeError("Removed platform scope cannot be reconstructed from catalog data")

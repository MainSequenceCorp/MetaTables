"""Remove replicated platform ownership policy from the application catalog.

Revision ID: 0010_remove_organization
Revises: 0009_execution_run_identity
"""

import sqlalchemy as sa
from alembic import context, op

revision = "0010_remove_organization"
down_revision = "0009_execution_run_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Catalog ownership removal requires an online collision preflight")
    connection = op.get_bind()
    if (
        connection.dialect.name == "sqlite"
        and connection.exec_driver_sql("PRAGMA foreign_keys").scalar()
    ):
        raise RuntimeError("Run catalog migrations through the catalog migration connection")
    # Check every stronger key before modifying any table. Operators must resolve
    # ambiguous rows explicitly; migration never picks a winner or deletes data.
    keys = {
        "meta_table": [("data_source_uid", "physical_schema", "physical_table_name")],
        "physical_operation": [("environment_uid", "idempotency_key")],
        "label": [("name",), ("slug",)],
    }
    for name, candidates in keys.items():
        table = sa.Table(name, sa.MetaData(), autoload_with=connection)
        for fields in candidates:
            columns = [table.c[field] for field in fields]
            collision = connection.execute(
                sa.select(sa.literal(1))
                .select_from(table)
                .group_by(*columns)
                .having(sa.func.count() > 1)
                .limit(1)
            ).first()
            if collision:
                raise RuntimeError(
                    f"Resolve duplicate {name} keys ({', '.join(fields)}) before upgrading; "
                    "no catalog rows have been changed"
                )
    for name in (
        "environment_policy",
        "application_team",
        "namespace",
        "meta_table",
        "physical_operation",
        "label",
        "update_node",
    ):
        with op.batch_alter_table(name) as batch:
            if name == "application_team":
                batch.drop_index("ix_application_team_organization")
            elif name == "namespace":
                batch.drop_index("ix_namespace_organization_name")
            elif name == "meta_table":
                batch.drop_constraint("uq_metatable_physical_identity", type_="unique")
                batch.create_unique_constraint(
                    "uq_metatable_physical_identity", list(keys[name][0])
                )
            elif name == "physical_operation":
                batch.drop_constraint("uq_physical_operation_idempotency", type_="unique")
                batch.create_unique_constraint(
                    "uq_physical_operation_idempotency", list(keys[name][0])
                )
            elif name == "label":
                for field in ("name", "slug"):
                    batch.drop_constraint(f"uq_label_organization_{field}", type_="unique")
                    batch.create_unique_constraint(f"uq_label_{field}", [field])
            batch.drop_column("organization_uid")
    op.drop_table("organization_member")


def downgrade() -> None:
    raise RuntimeError("Removed platform ownership cannot be reconstructed from application data")

"""Preserve external SQL identifiers up to the supported SQL Server width."""

from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0007_external_relation_names"
down_revision = "0006_local_credentials"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite does not enforce VARCHAR widths; no table recreation is needed.
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint("uq_metatable_physical_identity", "meta_table", type_="unique")
        op.alter_column(
            "meta_table",
            "physical_table_name",
            type_=catalog_string(128),
            existing_type=catalog_string(63),
            existing_nullable=False,
        )
        op.create_unique_constraint(
            "uq_metatable_physical_identity",
            "meta_table",
            ["data_source_uid", "physical_schema", "physical_table_name"],
        )


def downgrade():
    raise RuntimeError(
        "This migration is irreversible: external relation names cannot safely be truncated."
    )

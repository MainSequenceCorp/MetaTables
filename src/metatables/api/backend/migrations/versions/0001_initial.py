"""Initial MetaTables runtime schema.

Revision ID: 0001_initial
Revises: None

Frozen schema for the development baseline. System migration history is separate
from application-table migration histories in this same database.
"""

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "application_team",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("uid"),
    )
    op.create_table(
        "data_source",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=False),
        sa.Column("display_name", catalog_string(length=255), nullable=False),
        sa.Column("class_type", catalog_string(length=32), nullable=False),
        sa.Column("configuration", sa.JSON(), nullable=False),
        sa.Column("storage_access_mode", catalog_string(length=16), nullable=False),
        sa.Column("status", catalog_string(length=32), nullable=False),
        sa.Column("is_runtime", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "class_type IN ('sqlite', 'postgresql', 'timescale_db', 'mysql', 'mssql')",
            name="ck_source_engine",
        ),
        sa.CheckConstraint(
            "storage_access_mode IN ('read_write', 'read_only', 'disabled')",
            name="ck_source_access",
        ),
        sa.PrimaryKeyConstraint("uid"),
    )
    op.create_index(
        "uq_source_default",
        "data_source",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_default = true"),
        sqlite_where=sa.text("is_default = 1"),
    )
    op.create_index(
        "uq_source_runtime",
        "data_source",
        ["is_runtime"],
        unique=True,
        postgresql_where=sa.text("is_runtime = true"),
        sqlite_where=sa.text("is_runtime = 1"),
    )
    op.create_table(
        "label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("name", catalog_string(length=100), nullable=False),
        sa.Column("slug", catalog_string(length=120), nullable=False),
        sa.Column("description", catalog_text(), nullable=False),
        sa.Column("color", catalog_string(length=16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(name) > 0", name="ck_label_name_nonempty"),
        sa.CheckConstraint("length(slug) > 0", name="ck_label_slug_nonempty"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("name", name="uq_label_name"),
        sa.UniqueConstraint("slug", name="uq_label_slug"),
    )
    op.create_table(
        "namespace",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("name", catalog_string(length=255), nullable=False),
        sa.Column("description", catalog_text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(name) > 0", name="ck_namespace_name_nonempty"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("name", name="uq_namespace_name"),
    )
    op.create_table(
        "application_team_member",
        sa.Column("team_uid", sa.Uuid(), nullable=False),
        sa.Column("user_uid", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["team_uid"], ["application_team.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_uid", "user_uid"),
    )
    op.create_index(
        "ix_application_team_member_user", "application_team_member", ["user_uid"], unique=False
    )
    op.create_table(
        "meta_table",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("data_source_uid", sa.Uuid(), nullable=False),
        sa.Column("namespace_uid", sa.Uuid(), nullable=True),
        sa.Column("identifier", catalog_string(length=255), nullable=True),
        sa.Column("description", catalog_text(), nullable=True),
        sa.Column("kind", catalog_string(length=20), nullable=False),
        sa.Column("management_mode", catalog_string(length=32), nullable=False),
        sa.Column("schema_management_mode", catalog_string(length=32), nullable=False),
        sa.Column("provisioning_status", catalog_string(length=16), nullable=False),
        sa.Column("physical_schema", catalog_string(length=128), nullable=False),
        sa.Column("physical_table_name", catalog_string(length=63), nullable=False),
        sa.Column("table_contract", sa.JSON(), nullable=False),
        sa.Column("contract_version", catalog_string(length=64), nullable=False),
        sa.Column("introspection_snapshot", sa.JSON(), nullable=False),
        sa.Column("protect_from_deletion", sa.Boolean(), nullable=False),
        sa.Column("migration_package", catalog_string(length=128), nullable=True),
        sa.Column("migration_namespace", catalog_string(length=255), nullable=True),
        sa.Column("migration_provider_key", catalog_string(length=384), nullable=True),
        sa.Column("alembic_version_meta_table_uid", sa.Uuid(), nullable=True),
        sa.Column("alembic_revision", catalog_string(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('relational', 'time_index')", name="ck_metatable_kind"),
        sa.CheckConstraint(
            "management_mode <> 'external_registered' OR (schema_management_mode = 'external_registered' AND provisioning_status = 'active')",
            name="ck_metatable_external_active",
        ),
        sa.CheckConstraint(
            "management_mode IN ('platform_managed', 'external_registered')",
            name="ck_metatable_management_mode",
        ),
        sa.CheckConstraint(
            "provisioning_status <> 'reserved' OR (management_mode = 'platform_managed' AND schema_management_mode IN ('backend_managed', 'alembic_managed'))",
            name="ck_metatable_reserved_requires_platform_management",
        ),
        sa.CheckConstraint(
            "provisioning_status IN ('reserved', 'active')", name="ck_metatable_provisioning_status"
        ),
        sa.CheckConstraint(
            "schema_management_mode <> 'alembic_managed' OR (management_mode = 'platform_managed' AND protect_from_deletion = true)",
            name="ck_metatable_alembic_owned_protected",
        ),
        sa.CheckConstraint(
            "schema_management_mode IN ('backend_managed', 'alembic_managed', 'external_registered')",
            name="ck_metatable_schema_management_mode",
        ),
        sa.CheckConstraint("length(physical_table_name) > 0", name="ck_metatable_name_nonempty"),
        sa.ForeignKeyConstraint(
            ["alembic_version_meta_table_uid"], ["meta_table.uid"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["namespace_uid"], ["namespace.uid"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "data_source_uid",
            "physical_schema",
            "physical_table_name",
            name="uq_metatable_physical_identity",
        ),
    )
    op.create_index("ix_metatable_data_source", "meta_table", ["data_source_uid"], unique=False)
    op.create_index("ix_metatable_namespace", "meta_table", ["namespace_uid"], unique=False)
    op.create_index(
        "uq_metatable_identifier",
        "meta_table",
        ["identifier"],
        unique=True,
        postgresql_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
        sqlite_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
    )
    op.create_table(
        "namespace_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("namespace_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", catalog_string(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_namespace_grant_principal_kind"
        ),
        sa.CheckConstraint("NOT can_edit OR can_view", name="ck_namespace_grant_edit_implies_view"),
        sa.ForeignKeyConstraint(["namespace_uid"], ["namespace.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "namespace_uid", "principal_kind", "principal_uid", name="uq_namespace_grant_principal"
        ),
    )
    op.create_index(
        "ix_namespace_grant_principal",
        "namespace_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_table(
        "meta_table_column",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("name", catalog_string(length=128), nullable=False),
        sa.Column("logical_name", catalog_string(length=128), nullable=True),
        sa.Column("data_type", catalog_string(length=100), nullable=False),
        sa.Column("backend_type", catalog_string(length=128), nullable=True),
        sa.Column("nullable", sa.Boolean(), nullable=False),
        sa.Column("primary_key", sa.Boolean(), nullable=False),
        sa.Column("unique", sa.Boolean(), nullable=False),
        sa.Column("ordinal_position", sa.Integer(), nullable=False),
        sa.Column("description", catalog_text(), nullable=True),
        sa.Column("label", catalog_string(length=250), nullable=True),
        sa.Column("contract_fragment", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("meta_table_uid", "name", name="uq_metatable_column_name"),
    )
    op.create_index(
        "ix_metatable_column_order",
        "meta_table_column",
        ["meta_table_uid", "ordinal_position"],
        unique=False,
    )
    op.create_table(
        "meta_table_foreign_key",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("source_table_uid", sa.Uuid(), nullable=False),
        sa.Column("target_table_uid", sa.Uuid(), nullable=False),
        sa.Column("name", catalog_string(length=128), nullable=True),
        sa.Column("source_columns", sa.JSON(), nullable=False),
        sa.Column("target_columns", sa.JSON(), nullable=False),
        sa.Column("on_delete", catalog_string(length=32), nullable=False),
        sa.Column("contract_fragment", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["source_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("source_table_uid", "name", name="uq_metatable_fk_name"),
    )
    op.create_table(
        "meta_table_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", catalog_string(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_metatable_grant_principal_kind"
        ),
        sa.CheckConstraint("NOT can_edit OR can_view", name="ck_metatable_grant_edit_implies_view"),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "meta_table_uid", "principal_kind", "principal_uid", name="uq_metatable_grant_principal"
        ),
    )
    op.create_index(
        "ix_metatable_grant_principal",
        "meta_table_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_index(
        "ix_metatable_grant_table", "meta_table_grant", ["meta_table_uid"], unique=False
    )
    op.create_table(
        "meta_table_index",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("name", catalog_string(length=128), nullable=True),
        sa.Column("columns", sa.JSON(), nullable=False),
        sa.Column("unique", sa.Boolean(), nullable=False),
        sa.Column("method", catalog_string(length=64), nullable=True),
        sa.Column("expression", catalog_text(), nullable=True),
        sa.Column("contract_fragment", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("meta_table_uid", "name", name="uq_metatable_index_name"),
    )
    op.create_table(
        "meta_table_inherited_grant",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("source_namespace_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", catalog_string(length=8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.Column("granted_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_metatable_inherited_grant_principal_kind"
        ),
        sa.CheckConstraint(
            "NOT can_edit OR can_view", name="ck_metatable_inherited_grant_edit_implies_view"
        ),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint(
            "meta_table_uid",
            "source_namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_inherited_grant_source_principal",
        ),
    )
    op.create_index(
        "ix_metatable_inherited_grant_principal",
        "meta_table_inherited_grant",
        ["principal_kind", "principal_uid"],
        unique=False,
    )
    op.create_index(
        "ix_metatable_inherited_grant_table",
        "meta_table_inherited_grant",
        ["meta_table_uid"],
        unique=False,
    )
    op.create_table(
        "meta_table_label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("label_uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["label_uid"], ["label.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("label_uid", "meta_table_uid", name="uq_metatable_label_once"),
    )
    op.create_index(
        "ix_metatable_label_table", "meta_table_label", ["meta_table_uid"], unique=False
    )
    op.create_table(
        "physical_operation",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("data_source_uid", sa.Uuid(), nullable=False),
        sa.Column("meta_table_uid", sa.Uuid(), nullable=True),
        sa.Column("operation_kind", catalog_string(length=32), nullable=False),
        sa.Column("idempotency_key", catalog_string(length=128), nullable=False),
        sa.Column("status", catalog_string(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("safe_error_code", catalog_string(length=100), nullable=True),
        sa.Column("requested_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "operation_kind IN ('create_table', 'drop_table', 'clear_table', 'schema_migration')",
            name="ck_physical_operation_kind",
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'running', 'applied', 'failed', 'reconciliation_required')",
            name="ck_physical_operation_status",
        ),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("idempotency_key", name="uq_physical_operation_idempotency"),
    )
    op.create_index(
        "ix_physical_operation_status", "physical_operation", ["status", "created_at"], unique=False
    )
    op.create_index(
        "ix_physical_operation_table",
        "physical_operation",
        ["meta_table_uid", "created_at"],
        unique=False,
    )
    op.create_table(
        "time_index_table",
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("time_index_name", catalog_string(length=63), nullable=False),
        sa.Column("index_names", sa.JSON(), nullable=False),
        sa.Column("storage_layout", sa.JSON(), nullable=False),
        sa.Column("cadence", catalog_string(length=32), nullable=True),
        sa.Column("partition_strategy", catalog_string(length=32), nullable=True),
        sa.Column("index_stats", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("meta_table_uid"),
    )
    op.create_table(
        "update_node",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("output_table_uid", sa.Uuid(), nullable=False),
        sa.Column("code_repository_branch_uid", sa.Uuid(), nullable=True),
        sa.Column("update_hash", catalog_string(length=63), nullable=False),
        sa.Column("build_configuration", sa.JSON(), nullable=False),
        sa.Column("table_updater_source_code_git_hash", catalog_string(length=255), nullable=True),
        sa.Column("table_updater_source_code_ref", catalog_string(length=1024), nullable=True),
        sa.Column("ogm_dependencies_linked", sa.Boolean(), nullable=False),
        sa.Column("all_dependencies_update_priority", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["output_table_uid"], ["time_index_table.meta_table_uid"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("update_hash", "output_table_uid", name="uq_update_hash_output_table"),
    )
    op.create_index(
        "ix_update_node_branch", "update_node", ["code_repository_branch_uid"], unique=False
    )
    op.create_table(
        "update_dependency",
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("upstream_update_uid", sa.Uuid(), nullable=False),
        sa.CheckConstraint("update_uid <> upstream_update_uid", name="ck_update_no_self_edge"),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["upstream_update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("update_uid", "upstream_update_uid"),
    )
    op.create_table(
        "update_details",
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("active_update", sa.Boolean(), nullable=False),
        sa.Column("execution_run_uid", sa.Uuid(), nullable=True),
        sa.Column("update_pid", sa.Integer(), nullable=False),
        sa.Column("error_on_last_update", sa.Boolean(), nullable=False),
        sa.Column("last_update", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active_update_status", catalog_string(length=20), nullable=False),
        sa.Column("update_priority", sa.Integer(), nullable=False),
        sa.Column("last_updated_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("update_statistics", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("update_uid"),
    )
    op.create_table(
        "update_node_label",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("label_uid", sa.Uuid(), nullable=False),
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("created_by_user_uid", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["label_uid"], ["label.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
        sa.UniqueConstraint("label_uid", "update_uid", name="uq_update_node_label_once"),
    )
    op.create_index(
        "ix_update_node_label_update", "update_node_label", ["update_uid"], unique=False
    )
    op.create_table(
        "update_run",
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_on_update", sa.Boolean(), nullable=False),
        sa.Column("trace_id", catalog_string(length=255), nullable=True),
        sa.Column("updated_by_user_uid", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uid"),
    )
    op.create_index(
        "ix_update_run_update_start", "update_run", ["update_uid", "started_at"], unique=False
    )
    op.create_table(
        "update_table_dependency",
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.Column("upstream_table_uid", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["upstream_table_uid"], ["time_index_table.meta_table_uid"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("update_uid", "upstream_table_uid"),
    )


def downgrade() -> None:
    op.drop_table("update_table_dependency")
    op.drop_index("ix_update_run_update_start", table_name="update_run")
    op.drop_table("update_run")
    op.drop_index("ix_update_node_label_update", table_name="update_node_label")
    op.drop_table("update_node_label")
    op.drop_table("update_details")
    op.drop_table("update_dependency")
    op.drop_index("ix_update_node_branch", table_name="update_node")
    op.drop_table("update_node")
    op.drop_table("time_index_table")
    op.drop_index("ix_physical_operation_table", table_name="physical_operation")
    op.drop_index("ix_physical_operation_status", table_name="physical_operation")
    op.drop_table("physical_operation")
    op.drop_index("ix_metatable_label_table", table_name="meta_table_label")
    op.drop_table("meta_table_label")
    op.drop_index("ix_metatable_inherited_grant_table", table_name="meta_table_inherited_grant")
    op.drop_index("ix_metatable_inherited_grant_principal", table_name="meta_table_inherited_grant")
    op.drop_table("meta_table_inherited_grant")
    op.drop_table("meta_table_index")
    op.drop_index("ix_metatable_grant_table", table_name="meta_table_grant")
    op.drop_index("ix_metatable_grant_principal", table_name="meta_table_grant")
    op.drop_table("meta_table_grant")
    op.drop_table("meta_table_foreign_key")
    op.drop_index("ix_metatable_column_order", table_name="meta_table_column")
    op.drop_table("meta_table_column")
    op.drop_index("ix_namespace_grant_principal", table_name="namespace_grant")
    op.drop_table("namespace_grant")
    op.drop_index(
        "uq_metatable_identifier",
        table_name="meta_table",
        postgresql_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
        sqlite_where=sa.text("identifier IS NOT NULL AND identifier <> ''"),
    )
    op.drop_index("ix_metatable_namespace", table_name="meta_table")
    op.drop_index("ix_metatable_data_source", table_name="meta_table")
    op.drop_table("meta_table")
    op.drop_index("ix_application_team_member_user", table_name="application_team_member")
    op.drop_table("application_team_member")
    op.drop_table("namespace")
    op.drop_table("label")
    op.drop_index(
        "uq_source_runtime",
        table_name="data_source",
        postgresql_where=sa.text("is_runtime = true"),
        sqlite_where=sa.text("is_runtime = 1"),
    )
    op.drop_index(
        "uq_source_default",
        table_name="data_source",
        postgresql_where=sa.text("is_default = true"),
        sqlite_where=sa.text("is_default = 1"),
    )
    op.drop_table("data_source")
    op.drop_table("application_team")

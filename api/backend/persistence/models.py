"""First independent catalog records; Django identities are stored only as UIDs."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class EnvironmentPolicy(Base):
    """Application-owned protection gate keyed by Django Environment UID."""

    __tablename__ = "environment_policy"

    environment_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    protect_meta_tables_from_deletion: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class OrganizationMember(Base):
    """Application-owned admission for an authenticated User UID."""

    __tablename__ = "organization_member"

    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    user_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ApplicationTeam(Base):
    """A MetaTables Team, identified by a stable external UID."""

    __tablename__ = "application_team"
    __table_args__ = (Index("ix_application_team_organization", "organization_uid"),)

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ApplicationTeamMember(Base):
    """Local Team membership; removal revokes Team grant effects."""

    __tablename__ = "application_team_member"
    __table_args__ = (Index("ix_application_team_member_user", "user_uid"),)

    team_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("application_team.uid", ondelete="CASCADE"), primary_key=True
    )
    user_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)


class Namespace(Base):
    __tablename__ = "namespace"
    __table_args__ = (
        UniqueConstraint("environment_uid", "name", name="uq_namespace_environment_name"),
        CheckConstraint("length(name) > 0", name="ck_namespace_name_nonempty"),
        Index("ix_namespace_organization_name", "organization_uid", "name"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    environment_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MetaTable(Base):
    __tablename__ = "meta_table"
    __table_args__ = (
        UniqueConstraint(
            "organization_uid",
            "data_source_uid",
            "physical_schema",
            "physical_table_name",
            name="uq_metatable_physical_identity",
        ),
        CheckConstraint("kind IN ('relational', 'time_index')", name="ck_metatable_kind"),
        CheckConstraint(
            "management_mode IN ('platform_managed', 'external_registered')",
            name="ck_metatable_management_mode",
        ),
        CheckConstraint(
            "schema_management_mode IN "
            "('backend_managed', 'alembic_managed', 'external_registered')",
            name="ck_metatable_schema_management_mode",
        ),
        CheckConstraint(
            "provisioning_status IN ('reserved', 'active')",
            name="ck_metatable_provisioning_status",
        ),
        CheckConstraint(
            "provisioning_status <> 'reserved' OR "
            "(management_mode = 'platform_managed' AND "
            "schema_management_mode IN ('backend_managed', 'alembic_managed'))",
            name="ck_metatable_reserved_requires_platform_management",
        ),
        CheckConstraint(
            "schema_management_mode <> 'alembic_managed' OR "
            "(management_mode = 'platform_managed' AND protect_from_deletion = true)",
            name="ck_metatable_alembic_owned_protected",
        ),
        CheckConstraint(
            "management_mode <> 'external_registered' OR "
            "(schema_management_mode = 'external_registered' AND provisioning_status = 'active')",
            name="ck_metatable_external_active",
        ),
        CheckConstraint("length(physical_table_name) > 0", name="ck_metatable_name_nonempty"),
        Index("ix_metatable_environment", "environment_uid"),
        Index("ix_metatable_namespace", "namespace_uid"),
        Index("ix_metatable_data_source", "data_source_uid"),
        Index(
            "uq_metatable_environment_identifier",
            "environment_uid",
            "identifier",
            unique=True,
            postgresql_where=text("identifier IS NOT NULL AND identifier <> ''"),
            sqlite_where=text("identifier IS NOT NULL AND identifier <> ''"),
        ),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    environment_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    data_source_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    namespace_uid: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("namespace.uid", ondelete="SET NULL")
    )
    identifier: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    management_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_management_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    provisioning_status: Mapped[str] = mapped_column(String(16), nullable=False)
    physical_schema: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    physical_table_name: Mapped[str] = mapped_column(String(63), nullable=False)
    table_contract: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    contract_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="relational-table.v1"
    )
    introspection_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    protect_from_deletion: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    migration_package: Mapped[str | None] = mapped_column(String(128))
    migration_namespace: Mapped[str | None] = mapped_column(String(255))
    migration_provider_key: Mapped[str | None] = mapped_column(String(384))
    alembic_version_meta_table_uid: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="SET NULL")
    )
    alembic_revision: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


class MetaTableGrant(Base):
    """Local object grant to a platform User or Team UID."""

    __tablename__ = "meta_table_grant"
    __table_args__ = (
        UniqueConstraint(
            "meta_table_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_grant_principal",
        ),
        CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_metatable_grant_principal_kind"
        ),
        CheckConstraint("NOT can_edit OR can_view", name="ck_metatable_grant_edit_implies_view"),
        Index("ix_metatable_grant_principal", "principal_kind", "principal_uid"),
        Index("ix_metatable_grant_table", "meta_table_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    can_view: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    granted_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class NamespaceGrant(Base):
    """Explicit local Namespace grant, applied additively to assigned tables."""

    __tablename__ = "namespace_grant"
    __table_args__ = (
        UniqueConstraint(
            "namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_namespace_grant_principal",
        ),
        CheckConstraint(
            "principal_kind IN ('user', 'team')", name="ck_namespace_grant_principal_kind"
        ),
        CheckConstraint("NOT can_edit OR can_view", name="ck_namespace_grant_edit_implies_view"),
        Index("ix_namespace_grant_principal", "principal_kind", "principal_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    namespace_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("namespace.uid", ondelete="CASCADE"), nullable=False
    )
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    can_view: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    granted_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MetaTableInheritedGrant(Base):
    """A materialized Namespace grant that persists after unlink or deletion."""

    __tablename__ = "meta_table_inherited_grant"
    __table_args__ = (
        UniqueConstraint(
            "meta_table_uid",
            "source_namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_inherited_grant_source_principal",
        ),
        CheckConstraint(
            "principal_kind IN ('user', 'team')",
            name="ck_metatable_inherited_grant_principal_kind",
        ),
        CheckConstraint(
            "NOT can_edit OR can_view", name="ck_metatable_inherited_grant_edit_implies_view"
        ),
        Index("ix_metatable_inherited_grant_principal", "principal_kind", "principal_uid"),
        Index("ix_metatable_inherited_grant_table", "meta_table_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    source_namespace_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    can_view: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    granted_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class PhysicalOperation(Base):
    """Durable catalog-side outcome for an external physical operation."""

    __tablename__ = "physical_operation"
    __table_args__ = (
        UniqueConstraint(
            "organization_uid",
            "environment_uid",
            "idempotency_key",
            name="uq_physical_operation_idempotency",
        ),
        CheckConstraint(
            "operation_kind IN ('create_table', 'drop_table', 'clear_table', 'schema_migration')",
            name="ck_physical_operation_kind",
        ),
        CheckConstraint(
            "status IN ('planned', 'running', 'applied', 'failed', 'reconciliation_required')",
            name="ck_physical_operation_status",
        ),
        Index("ix_physical_operation_table", "meta_table_uid", "created_at"),
        Index("ix_physical_operation_status", "status", "created_at"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    environment_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    data_source_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    meta_table_uid: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="SET NULL")
    )
    operation_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="planned")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    safe_error_code: Mapped[str | None] = mapped_column(String(100))
    requested_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TimeIndexTable(Base):
    """Time-index-specific metadata; one catalog row extends one MetaTable."""

    __tablename__ = "time_index_table"

    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), primary_key=True
    )
    time_index_name: Mapped[str] = mapped_column(String(63), nullable=False)
    index_names: Mapped[list] = mapped_column(JSON, nullable=False)
    storage_layout: Mapped[dict] = mapped_column(JSON, nullable=False)
    cadence: Mapped[str | None] = mapped_column(String(32))
    partition_strategy: Mapped[str | None] = mapped_column(String(32))
    index_stats: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class MetaTableColumn(Base):
    __tablename__ = "meta_table_column"
    __table_args__ = (
        UniqueConstraint("meta_table_uid", "name", name="uq_metatable_column_name"),
        Index("ix_metatable_column_order", "meta_table_uid", "ordinal_position"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    logical_name: Mapped[str | None] = mapped_column(String(128))
    data_type: Mapped[str] = mapped_column(String(100), nullable=False)
    backend_type: Mapped[str | None] = mapped_column(String(128))
    nullable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    primary_key: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    unique: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ordinal_position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    description: Mapped[str | None] = mapped_column(Text)
    label: Mapped[str | None] = mapped_column(String(250))
    contract_fragment: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class MetaTableIndex(Base):
    __tablename__ = "meta_table_index"
    __table_args__ = (UniqueConstraint("meta_table_uid", "name", name="uq_metatable_index_name"),)

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str | None] = mapped_column(String(128))
    columns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    unique: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    method: Mapped[str | None] = mapped_column(String(64))
    expression: Mapped[str | None] = mapped_column(Text)
    contract_fragment: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class MetaTableForeignKey(Base):
    __tablename__ = "meta_table_foreign_key"
    __table_args__ = (UniqueConstraint("source_table_uid", "name", name="uq_metatable_fk_name"),)

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    target_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str | None] = mapped_column(String(128))
    source_columns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    target_columns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    on_delete: Mapped[str] = mapped_column(String(32), nullable=False, default="restrict")
    contract_fragment: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class Label(Base):
    """Organization-owned label with a public UID."""

    __tablename__ = "label"
    __table_args__ = (
        UniqueConstraint("organization_uid", "name", name="uq_label_organization_name"),
        UniqueConstraint("organization_uid", "slug", name="uq_label_organization_slug"),
        CheckConstraint("length(name) > 0", name="ck_label_name_nonempty"),
        CheckConstraint("length(slug) > 0", name="ck_label_slug_nonempty"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    color: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MetaTableLabel(Base):
    __tablename__ = "meta_table_label"
    __table_args__ = (
        UniqueConstraint("label_uid", "meta_table_uid", name="uq_metatable_label_once"),
        Index("ix_metatable_label_table", "meta_table_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    label_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("label.uid", ondelete="CASCADE"), nullable=False
    )
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    created_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))


class UpdateNode(Base):
    """Server-owned updater state; execution remains in the SDK during Stage 1."""

    __tablename__ = "update_node"
    __table_args__ = (
        UniqueConstraint("update_hash", "output_table_uid", name="uq_update_hash_output_table"),
        Index("ix_update_node_branch", "code_repository_branch_uid"),
        Index("ix_update_node_environment", "environment_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    environment_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    output_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("time_index_table.meta_table_uid", ondelete="CASCADE"),
        nullable=False,
    )
    code_repository_branch_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    update_hash: Mapped[str] = mapped_column(String(63), nullable=False)
    build_configuration: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    table_updater_source_code_git_hash: Mapped[str | None] = mapped_column(String(255))
    table_updater_source_code_ref: Mapped[str | None] = mapped_column(String(1024))
    ogm_dependencies_linked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    all_dependencies_update_priority: Mapped[list | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class UpdateNodeLabel(Base):
    __tablename__ = "update_node_label"
    __table_args__ = (
        UniqueConstraint("label_uid", "update_uid", name="uq_update_node_label_once"),
        Index("ix_update_node_label_update", "update_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    label_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("label.uid", ondelete="CASCADE"), nullable=False
    )
    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), nullable=False
    )
    created_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))


class UpdateDependency(Base):
    __tablename__ = "update_dependency"
    __table_args__ = (
        CheckConstraint("update_uid <> upstream_update_uid", name="ck_update_no_self_edge"),
    )

    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), primary_key=True
    )
    upstream_update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), primary_key=True
    )


class UpdateTableDependency(Base):
    __tablename__ = "update_table_dependency"

    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), primary_key=True
    )
    upstream_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("time_index_table.meta_table_uid", ondelete="CASCADE"),
        primary_key=True,
    )


class UpdateDetails(Base):
    __tablename__ = "update_details"

    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), primary_key=True
    )
    active_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    execution_run_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    update_pid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_on_last_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_update: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active_update_status: Mapped[str] = mapped_column(String(20), nullable=False, default="Q")
    update_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_updated_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    update_statistics: Mapped[dict | None] = mapped_column(JSON)


class UpdateRun(Base):
    __tablename__ = "update_run"
    __table_args__ = (Index("ix_update_run_update_start", "update_uid", "started_at"),)

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_on_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trace_id: Mapped[str | None] = mapped_column(String(255))
    updated_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))

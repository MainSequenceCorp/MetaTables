"""MetaTables catalog records and UID-scoped resource identities."""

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
    LargeBinary,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables.api.backend.backends.catalog_types import catalog_string as String
from metatables.api.backend.backends.catalog_types import catalog_text as Text
from metatables.api.backend.backends.catalog_types import credential_text, relation_name_type
from metatables.api.backend.domain.access_roles import allows as action_allowed
from metatables.api.backend.domain.access_roles import roles_allowing


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class CredentialVault(Base):
    """Local catalog identity and authenticated key checks; never root keys."""

    __tablename__ = "credential_vault"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    catalog_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    active_key_id: Mapped[str | None] = mapped_column(String(64))
    key_checks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class Credential(Base):
    """Private local credentials. Hosted credentials remain managed SDK Secrets."""

    __tablename__ = "credential"
    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    nonce: Mapped[str] = mapped_column(String(32), nullable=False)
    ciphertext: Mapped[str] = mapped_column(credential_text(), nullable=False)
    created_by_user_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class SQLSecurityState(Base):
    """Singleton admission lock and durable privilege reconciliation state."""

    __tablename__ = "sql_security_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ready: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # The last full security check: trigger, outcome, times, statements or error (ADR 0023).
    last_check: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class SQLPrincipal(Base):
    """Cached platform membership facts; never database passwords."""

    __tablename__ = "sql_principal"
    user_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    teams: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Organization admins hold every table's data (ADR 0024) through the admin role.
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # A workload's code repository branch: its login is a member of the branch's role (ADR 0029).
    branch_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    credential_revision: Mapped[str] = mapped_column(String(64), nullable=False)


class UploadReceipt(Base):
    """Permanent chunk-key tombstone and outcome; never stores uploaded rows."""

    __tablename__ = "upload_receipt"
    key: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    operation_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    actor_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    table_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    update_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    overwrite: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    reconciliation_note: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class SQLTablePolicy(Base):
    """Physical safeguards verified during registration/schema management."""

    __tablename__ = "sql_table_policy"
    table_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    schema_name: Mapped[str | None] = mapped_column(String(255))
    table_name: Mapped[str] = mapped_column(String(255), nullable=False)
    writable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # {schema, table, on_delete, on_update} per foreign key whose actions modify
    # another table; read by the impact pre-flight (ADR 0016).
    cascade_targets: Mapped[list | None] = mapped_column(JSON, default=list)


class DataSource(Base):
    """Connection registration with opaque CredentialStore UUID references."""

    __tablename__ = "data_source"
    __table_args__ = (
        CheckConstraint("class_type IN ('sqlite', 'postgresql', 'timescale_db', 'mysql', 'mssql')", name="ck_source_engine"),
        CheckConstraint("storage_access_mode IN ('read_write', 'read_only', 'disabled')", name="ck_source_access"),
        Index("uq_source_runtime", "is_runtime", unique=True,
              postgresql_where=text("is_runtime = true"), sqlite_where=text("is_runtime = 1")),
        Index("uq_source_default", "is_default", unique=True,
              postgresql_where=text("is_default = true"), sqlite_where=text("is_default = 1")),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    created_by_user_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    class_type: Mapped[str] = mapped_column(String(32), nullable=False)
    configuration: Mapped[dict] = mapped_column(JSON, nullable=False)
    storage_access_mode: Mapped[str] = mapped_column(String(16), default="read_write", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="AVAILABLE", nullable=False)
    is_runtime: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class Namespace(Base):
    __tablename__ = "namespace"
    __table_args__ = (
        UniqueConstraint("name", name="uq_namespace_name"),
        CheckConstraint("length(name) > 0", name="ck_namespace_name_nonempty"),
    )
    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    # The workload whose registration created it, if one did. The people who manage that
    # workload manage the namespace's access (ADR 0024); it grants nothing else.
    created_by_workload_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))


class MetaTable(Base):
    __tablename__ = "meta_table"
    __table_args__ = (
        UniqueConstraint(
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
        Index("ix_metatable_data_source", "data_source_uid"),
        Index(
            "uq_metatable_identifier",
            "identifier",
            unique=True,
            postgresql_where=text("identifier IS NOT NULL AND identifier <> ''"),
            sqlite_where=text("identifier IS NOT NULL AND identifier <> ''"),
        ),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    data_source_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    identifier: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text())
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    management_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_management_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    provisioning_status: Mapped[str] = mapped_column(String(16), nullable=False)
    physical_schema: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    physical_table_name: Mapped[str] = mapped_column(relation_name_type(), nullable=False)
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
    # Attribution only; it grants nothing (ADR 0002, 2026-10-09 amendment).
    created_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


class MetaTableNamespace(Base):
    """A table's membership in a namespace; a table can be in several (ADR 0028).

    ``declared`` memberships follow the application's code and are changed by its
    migration; ``manual`` ones were added by a person and no registration touches them.
    """

    __tablename__ = "meta_table_namespace"
    __table_args__ = (
        CheckConstraint("source IN ('declared', 'manual')", name="ck_meta_table_namespace_source"),
        Index("ix_meta_table_namespace_namespace", "namespace_uid", "meta_table_uid"),
    )

    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), primary_key=True
    )
    namespace_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("namespace.uid", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="declared")
    added_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class GrantAccess:
    """A binding: one role (ADR 0024) granted to one User, Team or branch (ADR 0029) on one object."""

    object_kind = ""

    def allows(self, action):
        return action_allowed(self.object_kind, self.access_level, action)

    @classmethod
    def allowing(cls, action):
        """SQL: the binding's role includes ``action``."""
        return cls.access_level.in_(roles_allowing(cls.object_kind, action))


# ``explicit``: granted through the access routes or migrated; ``creator``: given to whoever
# created the object; ``converted``: rewritten from an older role; ``declared``: a branch's role
# declared by its own migration; ``owning``: the branch that owns a namespace (ADR 0029).
GRANT_SOURCES = "source IN ('explicit', 'creator', 'converted', 'declared', 'owning')"


class MetaTableGrant(GrantAccess, Base):
    """Local object grant to a platform User, Team or code repository branch UID."""

    __tablename__ = "meta_table_grant"
    object_kind = "table"
    __table_args__ = (
        UniqueConstraint(
            "meta_table_uid",
            "principal_kind",
            "principal_uid",
            name="uq_metatable_grant_principal",
        ),
        CheckConstraint(
            "principal_kind IN ('user', 'team', 'branch')", name="ck_metatable_grant_principal_kind"
        ),
        CheckConstraint(GRANT_SOURCES, name="ck_metatable_grant_source"),
        CheckConstraint("access_level IN ('metadata_viewer', 'data_viewer', 'data_writer', 'editor', 'owner')", name="ck_metatable_grant_access_level"),
        Index("ix_metatable_grant_principal", "principal_kind", "principal_uid"),
        Index("ix_metatable_grant_table", "meta_table_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), nullable=False
    )
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    access_level: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
    granted_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # How the binding came to be (ADR 0029): only ``declared`` bindings change at finalization.
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="explicit", server_default="explicit")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class NamespaceGrant(GrantAccess, Base):
    """Live Namespace access inherited by its current tables."""

    __tablename__ = "namespace_grant"
    object_kind = "namespace"

    def inherits(self, action):
        """The table role of the same name, given to every table in the namespace, includes ``action``."""
        return action_allowed("table", self.access_level, action)

    @classmethod
    def inherited_allowing(cls, action):
        """SQL: the table role of the same name, which this binding gives every table in the
        namespace, includes the table action ``action``."""
        return cls.access_level.in_(roles_allowing("table", action))
    __table_args__ = (
        UniqueConstraint(
            "namespace_uid",
            "principal_kind",
            "principal_uid",
            name="uq_namespace_grant_principal",
        ),
        CheckConstraint(
            "principal_kind IN ('user', 'team', 'branch')", name="ck_namespace_grant_principal_kind"
        ),
        CheckConstraint(GRANT_SOURCES, name="ck_namespace_grant_source"),
        CheckConstraint("access_level IN ('metadata_viewer', 'data_viewer', 'data_writer', 'editor', 'owner')", name="ck_namespace_grant_access_level"),
        Index("ix_namespace_grant_principal", "principal_kind", "principal_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    namespace_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("namespace.uid", ondelete="CASCADE"), nullable=False
    )
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    access_level: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
    granted_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # How the binding came to be (ADR 0029): only ``declared`` bindings change at finalization.
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="explicit", server_default="explicit")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class GrantAudit(Base):
    """Append-only grant history; no target FK so deletion retains attribution."""

    __tablename__ = "grant_audit"
    __table_args__ = (Index("ix_grant_audit_target", "target_kind", "target_uid", "created_at"),)
    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    principal_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    principal_uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    previous_access: Mapped[str | None] = mapped_column(String(16))
    new_access: Mapped[str | None] = mapped_column(String(16))
    actor_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    reason: Mapped[str] = mapped_column(String(80), nullable=False, default="grant_change")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class PhysicalOperation(Base):
    """Durable catalog-side outcome for an external physical operation."""

    __tablename__ = "physical_operation"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key",
            name="uq_physical_operation_idempotency",
        ),
        CheckConstraint(
            "operation_kind IN ('create_table', 'drop_table', 'clear_table', 'schema_migration', 'timescale_policy')",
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
    description: Mapped[str | None] = mapped_column(Text())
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
    expression: Mapped[str | None] = mapped_column(Text())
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


class MetaTableSearchDocument(Base):
    """A table's search document, rewritten in every transaction that changes its metadata.

    ``vector_document_hash`` names the document version the stored vectors embed;
    vectors are usable only while it equals ``document_hash`` (ADR 0018).
    """

    __tablename__ = "meta_table_search_document"

    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), primary_key=True
    )
    document: Mapped[str] = mapped_column(Text(), nullable=False)
    document_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    vector_model: Mapped[str | None] = mapped_column(String(128))
    vector_document_hash: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MetaTableSearchVector(Base):
    """One float32 embedding per document chunk."""

    __tablename__ = "meta_table_search_vector"

    meta_table_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("meta_table.uid", ondelete="CASCADE"), primary_key=True
    )
    chunk: Mapped[int] = mapped_column(Integer, primary_key=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    document_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class Label(Base):
    """Catalog-owned label with a public UID."""

    __tablename__ = "label"
    __table_args__ = (
        UniqueConstraint("name", name="uq_label_name"),
        UniqueConstraint("slug", name="uq_label_slug"),
        CheckConstraint("length(name) > 0", name="ck_label_name_nonempty"),
        CheckConstraint("length(slug) > 0", name="ck_label_slug_nonempty"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text(), nullable=False, default="")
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
    """Server-owned updater state; execution runs in the MetaTables client."""

    __tablename__ = "update_node"
    __table_args__ = (
        UniqueConstraint("update_hash", "output_table_uid", name="uq_update_hash_output_table"),
        Index("ix_update_node_branch", "code_repository_branch_uid"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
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
    log_capture: Mapped[dict | None] = mapped_column(JSON)
    __tablename__ = "update_run"
    __table_args__ = (
        Index("ix_update_run_update_start", "update_uid", "started_at"),
        Index("ix_update_run_invocation", "invocation_uid"),
        Index("ix_update_run_admission", "admission_uid", unique=True),
        Index("ix_update_run_trace", "trace_id"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_on_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The runner's execution UUID, shared by every node of one execution (ADR 0034).
    execution_uid: Mapped[str | None] = mapped_column(String(255))
    # The platform trace of the request that started the run; none outside a trace.
    trace_id: Mapped[str | None] = mapped_column(String(32))
    updated_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # The invocation this execution is a node of (ADR 0031); none for imported history.
    invocation_uid: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("update_invocation.uid", ondelete="SET NULL", name="fk_update_run_invocation_uid"),
    )
    admission_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    admission_fingerprint: Mapped[str | None] = mapped_column(String(64))


class UpdateInvocation(Base):
    """One run of a graph of updaters: its saved plan and every node's state (ADR 0031)."""

    __tablename__ = "update_invocation"
    __table_args__ = (
        Index("ix_update_invocation_start", "started_at"),
        Index("ix_update_invocation_trace", "trace_id"),
    )

    uid: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Whether any head ended neither succeeded nor skipped.
    failed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The runner's execution UUID; a node's start must carry it (ADR 0032, ADR 0034).
    execution_uid: Mapped[str | None] = mapped_column(String(255))
    # The platform trace of the request that opened the invocation; none outside a trace.
    trace_id: Mapped[str | None] = mapped_column(String(32))
    started_by_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    job_run_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # The one other user that may start this invocation's nodes: the workload User of
    # the Job whose runs execute them (ADR 0032). None for an in-process run.
    node_runner_user_uid: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    node_states: Mapped[dict] = mapped_column(JSON, nullable=False)


class UpdateInvocationHead(Base):
    """A head of an invocation: a node no other node of its graph depends on."""

    __tablename__ = "update_invocation_head"
    __table_args__ = (Index("ix_update_invocation_head_update", "update_uid", "invocation_uid"),)

    invocation_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_invocation.uid", ondelete="CASCADE"), primary_key=True
    )
    update_uid: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("update_node.uid", ondelete="CASCADE"), primary_key=True
    )


# Rewrite search documents in every catalog transaction that changes table metadata.
from metatables.api.backend.search import index as _search_index  # noqa: E402,F401

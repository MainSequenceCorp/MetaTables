"""Pure runtime descriptor schema shared by the API and clients."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class HostedEnvironment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    uid: str | None
    status: Literal["verified", "not_found", "unavailable", "not_configured"]
    name: str | None = None
    is_production: bool | None = None
    required_repository_branch: str | None = None


class RuntimeBootstrapDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["unconfigured", "migration_required", "registration_required", "migrating", "ready", "incompatible", "unavailable"]
    error: str | None = None
    candidate: dict | None = None
    current_revisions: list[str]
    required_revisions: list[str]
    pending_revisions: list[str] = Field(default_factory=list)
    migration_status: Literal["unconfigured", "up_to_date", "pending", "incompatible", "unavailable", "migrating"] | None = None
    migration_error: str | None = None
    active: bool
    can_configure: bool
    selected_source_uid: str | None = None


class CredentialStoreDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["unconfigured", "sdk_secrets", "local_encrypted"]
    status: Literal["uninitialized", "unavailable", "ready", "managed"]
    error: str | None = None


from .transfer_contract import TransferLimits


class RuntimeContext(BaseModel):
    transfer_limits: TransferLimits | None = None
    application_migrations_available: bool = False
    credential_store: CredentialStoreDescriptor | None = None
    is_admin: bool = False
    user_uid: str | None = None
    model_config = ConfigDict(extra="forbid", frozen=True)
    git_source: dict[str, str] | None
    local_mode: bool = False
    local_mode_available: bool = False
    runtime_switch_available: bool = False
    runtime_instance_id: str | None = None
    runtime_switch_error: str | None = None
    api_endpoint: str = ""
    hosted_environment: HostedEnvironment | None = None
    hosted_environment_target: HostedEnvironment | None = None
    data_source_selection: Literal["local_workspace", "catalog_default", "runtime_override", "runtime_binding"] = "catalog_default"
    data_source_error: str | None = None
    bootstrap: RuntimeBootstrapDescriptor | None = None
    hosted_bootstrap: RuntimeBootstrapDescriptor | None = None
    dialect: Literal["sqlite", "postgresql", "mysql", "mssql"] | None
    paramstyle: Literal["named", "pyformat", "qmark"] | None
    data_source: dict | None
    default_schema: str | None

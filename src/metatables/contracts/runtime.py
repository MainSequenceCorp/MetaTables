"""Pure runtime descriptor schema shared by the API and clients.

Clients parse these from the API's response. They ignore fields they do not know,
so a client can talk to an API that is older or newer than itself; a breaking
change belongs in a new field or contract version, never in a field's removal.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DataSourceResolutionError(RuntimeError):
    """The selected API cannot supply a usable, consistent DataSource target."""


class HostedEnvironment(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    uid: str | None
    status: Literal["verified", "not_found", "unavailable", "not_configured"]
    name: str | None = None
    is_production: bool | None = None
    required_repository_branch: str | None = None


class HostedAgent(BaseModel):
    """The Harness Agent this API's branch deploys, as the API's workload sees it."""
    model_config = ConfigDict(extra="ignore", frozen=True)
    uid: str | None
    status: Literal["verified", "not_found", "unavailable", "not_configured"]
    name: str | None = None


class RuntimeBootstrapDescriptor(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    status: Literal["unconfigured", "migration_required", "registration_required", "migrating", "ready", "incompatible", "unavailable"]
    error: str | None = None
    candidate: dict | None = None
    managed_by: Literal["settings", "deployment"] = "settings"
    declaration: dict | None = None
    current_revisions: list[str]
    required_revisions: list[str]
    pending_revisions: list[str] = Field(default_factory=list)
    migration_status: Literal["unconfigured", "up_to_date", "pending", "incompatible", "unavailable", "migrating"] | None = None
    migration_error: str | None = None
    active: bool
    can_configure: bool
    selected_source_uid: str | None = None


class CredentialStoreDescriptor(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    provider: Literal["unconfigured", "sdk_secrets", "local_encrypted"]
    status: Literal["uninitialized", "unavailable", "ready", "managed"]
    error: str | None = None


from metatables.contracts.transfer import TransferLimits


class RuntimeContext(BaseModel):
    transfer_limits: TransferLimits | None = None
    credential_store: CredentialStoreDescriptor | None = None
    is_admin: bool = False
    user_uid: str | None = None
    model_config = ConfigDict(extra="ignore", frozen=True)
    git_source: dict[str, str] | None
    local_mode: bool = False
    local_mode_available: bool = False
    runtime_instance_id: str | None = None
    api_endpoint: str = ""
    hosted_environment: HostedEnvironment | None = None
    hosted_agent: HostedAgent | None = None
    data_source_selection: Literal["local_workspace", "catalog_default", "runtime_override", "runtime_binding"] = "catalog_default"
    data_source_error: str | None = None
    bootstrap: RuntimeBootstrapDescriptor | None = None
    dialect: Literal["postgresql", "sqlite", "mysql", "mssql"] | None
    paramstyle: Literal["pyformat", "named", "qmark"] | None
    data_source: dict | None
    default_schema: str | None

    def require_data_source_uid(self) -> str:
        """Validate runtime selection without changing the public dictionary shape."""
        if self.data_source is None or self.data_source_error:
            raise DataSourceResolutionError(
                "The MetaTables API has no usable runtime DataSource. "
                "Initialize it in Settings in Local mode; a hosted API's deployment initializes its declared runtime database."
            )
        uid = self.data_source.get("uid")
        if not isinstance(uid, str) or not uid.strip():
            raise DataSourceResolutionError(
                "The MetaTables API returned a runtime DataSource without a valid UID."
            )
        return uid.strip()

    def require_sql_dialect(self) -> tuple[str, str]:
        """Read one coherent SQL wire contract from the selected runtime."""
        self.require_data_source_uid()
        expected = {"postgresql": "pyformat", "sqlite": "qmark", "mysql": "pyformat", "mssql": "qmark"}
        if self.dialect not in expected or self.paramstyle is None:
            raise DataSourceResolutionError(
                "The MetaTables API returned an incomplete or inconsistent DataSource SQL dialect."
            )
        if self.paramstyle != expected[self.dialect]:
            # MetaTables 0.1.71 moved SQLite from named to positional parameters (#121).
            raise DataSourceResolutionError(
                "The MetaTables API returned an inconsistent DataSource SQL dialect: it binds "
                f"{self.dialect} statements with {self.paramstyle!r} parameters and this client "
                f"compiles them with {expected[self.dialect]!r}. Install the same "
                "mainsequence-metatable version as the API."
            )
        return self.dialect, self.paramstyle

"""DataSource capability admission ported from the Django TS storage boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

StorageAccessMode = Literal["read_write", "read_only", "disabled"]
DataSourceAccess = Literal["read", "write"]

CAPABILITIES = frozenset(
    {
        "supports_postgresql_connection",
        "supports_readonly_sql",
        "supports_dynamic_tables",
        "supports_table_registration",
        "supports_table_introspection",
        "supports_compiled_select",
        "supports_compiled_insert",
        "supports_compiled_update",
        "supports_compiled_upsert",
        "supports_compiled_delete",
        "supports_table_ddl",
        "supports_schema_migrations",
        "supports_time_indexed_fetch",
        "supports_timescale_extension",
        "supports_hypertables",
        "supports_compression_policy",
        "supports_retention_policy",
    }
)


class DataSourceAdmissionError(ValueError):
    def __init__(self, code: str, message: str, *, status_code: int, field: str = "data_source"):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.field = field


@dataclass(frozen=True)
class DataSourceCapabilities:
    """Trusted Django snapshot; it does not contain database credentials."""

    uid: UUID
    organization_uid: UUID
    storage_access_mode: StorageAccessMode
    default_schema: str
    enabled_capabilities: frozenset[str]

    def __post_init__(self) -> None:
        if self.storage_access_mode not in ("read_write", "read_only", "disabled"):
            raise ValueError("Unknown storage_access_mode")
        if not self.default_schema or "\x00" in self.default_schema:
            raise ValueError("Invalid DataSource default schema")
        if self.enabled_capabilities - CAPABILITIES:
            raise ValueError("Unknown DataSource capabilities")

    def require_access(self, *, access: DataSourceAccess, operation: str) -> None:
        if access not in ("read", "write"):
            raise ValueError("access must be read or write")
        if self.storage_access_mode == "disabled":
            raise DataSourceAdmissionError(
                "data_source_runtime_access_disabled",
                "The selected data source is disabled for runtime reads and writes.",
                status_code=403,
            )
        if access == "write" and self.storage_access_mode != "read_write":
            raise DataSourceAdmissionError(
                "data_source_write_blocked",
                "The selected data source is configured as read-only; storage writes are blocked.",
                status_code=403,
            )

    def require_capability(self, capability: str, *, status_code: int = 409) -> None:
        if capability not in CAPABILITIES:
            raise ValueError("Unknown DataSource capability")
        if capability not in self.enabled_capabilities:
            raise DataSourceAdmissionError(
                "unsupported_data_source_capability",
                f"The selected data source does not support {capability}.",
                status_code=status_code,
            )

    def require_operation(
        self,
        *,
        operation: str,
        access: DataSourceAccess,
        capability: str | None = None,
    ) -> None:
        self.require_access(access=access, operation=operation)
        if capability is not None:
            self.require_capability(capability)

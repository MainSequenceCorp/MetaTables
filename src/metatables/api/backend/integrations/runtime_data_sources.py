"""Storage material and validation owned by the MetaTables API."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from metatables.api.backend.backends.contracts import OperationContext
from metatables.api.backend.domain.data_source_rules import StorageAccessMode


@dataclass(frozen=True)
class DataSourceMetadata:
    uid: UUID
    class_type: str | None = None
    status: str | None = None
    storage_access_mode: str | None = None
    display_name: str | None = None
    default_schema: str | None = None


class DataSourceIntegrationError(RuntimeError):
    """A safe error that never includes database or workload credentials."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class ConnectionSettings:
    host: str
    port: int
    database_name: str
    database_user: str
    password: str | None
    ssl_mode: str
    default_schema: str
    default_charset: str | None
    connection_timezone: str | None
    tls_ca_certificate: str | None
    tls_client_certificate: str | None
    tls_client_key: str | None


@dataclass(frozen=True, repr=False)
class MSSQLConnectionSettings:
    host: str
    port: int
    database_name: str
    database_user: str
    password: str | None
    default_schema: str
    encrypt: bool = True
    trust_server_certificate: bool = False


@dataclass(frozen=True, repr=False)
class SQLiteConnectionSettings:
    path: Path
    default_schema: str = "public"


@dataclass(frozen=True, repr=False)
class RuntimeDataSource:
    uid: UUID
    class_type: str
    status: str
    storage_access_mode: StorageAccessMode
    connection: ConnectionSettings | SQLiteConnectionSettings | MSSQLConnectionSettings
    display_name: str | None = None
    extra_arguments: dict | None = None
    operation_context: OperationContext | None = field(default=None, repr=False, compare=False)
    execution_identity: object | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self.storage_access_mode not in ("read_write", "read_only", "disabled"):
            raise ValueError("Unknown storage_access_mode")
        if not self.connection.default_schema or "\x00" in self.connection.default_schema:
            raise ValueError("Invalid DataSource default schema")

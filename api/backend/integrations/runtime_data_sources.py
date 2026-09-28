"""Storage material and validation owned by the MetaTables API."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities


@dataclass(frozen=True)
class DataSourceMetadata:
    uid: UUID
    class_type: str | None = None
    status: str | None = None
    storage_access_mode: str | None = None
    display_name: str | None = None
    environment_name: str | None = None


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
class SQLiteConnectionSettings:
    path: Path
    default_schema: str = "public"


@dataclass(frozen=True, repr=False)
class RuntimeDataSource:
    uid: UUID
    organization_uid: UUID
    environment_uid: UUID
    class_type: str
    status: str
    capabilities: DataSourceCapabilities
    connection: ConnectionSettings | SQLiteConnectionSettings
    display_name: str | None = None
    environment_name: str | None = None
    extra_arguments: dict | None = None

    @property
    def storage_access_mode(self) -> str:
        return self.capabilities.storage_access_mode


def _nonempty_string(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DataSourceIntegrationError("invalid_data_source_response")
    return value


def _optional_string(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise DataSourceIntegrationError("invalid_data_source_response")


def _uuid(value: Any) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DataSourceIntegrationError("invalid_data_source_response") from exc


def parse_runtime_data_source(
    payload: Any,
    *,
    expected_uid: UUID,
    expected_organization_uid: UUID,
    expected_environment_uid: UUID,
) -> RuntimeDataSource:
    """Validate a single source and its trusted release/Organization scope."""

    if not isinstance(payload, dict):
        raise DataSourceIntegrationError("invalid_data_source_response")
    connection = payload.get("connection")
    capability_values = payload.get("capabilities")
    if not isinstance(connection, dict) or not isinstance(capability_values, dict):
        raise DataSourceIntegrationError("invalid_data_source_response")
    uid = _uuid(payload.get("data_source_uid"))
    organization_uid = _uuid(payload.get("organization_uid"))
    environment_uid = _uuid(payload.get("organization_environment_uid"))
    if (
        uid != expected_uid
        or organization_uid != expected_organization_uid
        or environment_uid != expected_environment_uid
    ):
        raise DataSourceIntegrationError("data_source_scope_mismatch")
    if set(capability_values) != CAPABILITIES or any(
        type(value) is not bool for value in capability_values.values()
    ):
        raise DataSourceIntegrationError("invalid_data_source_response")
    port = connection.get("port")
    if type(port) is not int or port < 1 or port > 65535:
        raise DataSourceIntegrationError("invalid_data_source_response")
    settings = ConnectionSettings(
        host=_nonempty_string(connection.get("host")),
        port=port,
        database_name=_nonempty_string(connection.get("database_name")),
        database_user=_nonempty_string(connection.get("database_user")),
        password=_optional_string(connection.get("password")),
        ssl_mode=_nonempty_string(connection.get("ssl_mode")),
        default_schema=_nonempty_string(connection.get("default_schema")),
        default_charset=_optional_string(connection.get("default_charset")),
        connection_timezone=_optional_string(connection.get("connection_timezone")),
        tls_ca_certificate=_optional_string(connection.get("tls_ca_certificate")),
        tls_client_certificate=_optional_string(connection.get("tls_client_certificate")),
        tls_client_key=_optional_string(connection.get("tls_client_key")),
    )
    try:
        capabilities = DataSourceCapabilities(
            uid=uid,
            organization_uid=organization_uid,
            storage_access_mode=_nonempty_string(payload.get("storage_access_mode")),
            default_schema=settings.default_schema,
            enabled_capabilities=frozenset(
                name for name, enabled in capability_values.items() if enabled
            ),
        )
    except ValueError as exc:
        raise DataSourceIntegrationError("invalid_data_source_response") from exc
    return RuntimeDataSource(
        uid=uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        class_type=_nonempty_string(payload.get("class_type")),
        status=_nonempty_string(payload.get("status")),
        capabilities=capabilities,
        connection=settings,
        display_name=_optional_string(payload.get('display_name')),
        environment_name=_optional_string(payload.get('organization_environment_name')),
        extra_arguments=payload.get('extra_arguments') if isinstance(payload.get('extra_arguments'), dict) else None,
    )

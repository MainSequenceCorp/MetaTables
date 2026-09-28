"""Resolve registered sources and ordinary platform Secrets at connection time."""

from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    DataSourceIntegrationError,
    DataSourceMetadata,
    RuntimeDataSource,
    SQLiteConnectionSettings,
)
from api.backend.persistence.models import DataSource


class SourceConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = Field(min_length=1, max_length=255)
    database_user: str = Field(min_length=1, max_length=255)
    default_schema: str = Field(default="public", min_length=1, max_length=128)
    ssl_mode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = "require"
    password_secret_uid: UUID | None = None
    tls_ca_secret_uid: UUID | None = None
    tls_certificate_secret_uid: UUID | None = None
    tls_key_secret_uid: UUID | None = None


def resolve_secret(uid):
    if uid is None:
        return None
    from mainsequence.client import Secret
    try:
        secret = Secret.get_by_uid(str(uid))
        if secret.value is None:
            raise ValueError("Secret has no value")
        return secret.value.get_secret_value()
    except Exception as exc:
        # Keep the SDK's missing-Environment error on paths that actually need it.
        from mainsequence.code_repository_context import (
            CodeRepositoryEnvironmentContextRequiredError,
        )
        if isinstance(exc, CodeRepositoryEnvironmentContextRequiredError):
            raise
        raise DataSourceIntegrationError("data_source_secret_unavailable") from None


def capabilities_for(engine):
    enabled = CAPABILITIES
    if engine != "timescale_db":
        enabled = enabled - {"supports_timescale_extension", "supports_hypertables",
                             "supports_compression_policy", "supports_retention_policy"}
    if engine == "sqlite":
        enabled = enabled - {"supports_postgresql_connection"}
    return enabled


def resolve_source(row, secret_resolver=resolve_secret):
    if row.storage_access_mode == "disabled":
        raise DataSourceIntegrationError("data_source_runtime_access_disabled")
    if row.class_type == "sqlite":
        connection = SQLiteConnectionSettings(path=Path(row.configuration["path"]))
    else:
        config = SourceConfiguration.model_validate(row.configuration)
        connection = ConnectionSettings(
            host=config.host, port=config.port, database_name=config.database_name,
            database_user=config.database_user, default_schema=config.default_schema,
            ssl_mode=config.ssl_mode, password=secret_resolver(config.password_secret_uid),
            tls_ca_certificate=secret_resolver(config.tls_ca_secret_uid),
            tls_client_certificate=secret_resolver(config.tls_certificate_secret_uid),
            tls_client_key=secret_resolver(config.tls_key_secret_uid),
            default_charset=None, connection_timezone=None,
        )
    return RuntimeDataSource(
        uid=row.uid, class_type=row.class_type, display_name=row.display_name, status=row.status,
        capabilities=DataSourceCapabilities(uid=row.uid, storage_access_mode=row.storage_access_mode,
                                            default_schema=connection.default_schema,
                                            enabled_capabilities=capabilities_for(row.class_type)),
        connection=connection,
    )


class CatalogDataSourceProvider:
    def __init__(self, session_factory, secret_resolver=resolve_secret):
        self.session_factory = session_factory
        self.secret_resolver = secret_resolver

    def default_uid(self):
        with self.session_factory() as session:
            uid = session.scalar(select(DataSource.uid).where(DataSource.is_default.is_(True)))
            if uid is None:
                raise DataSourceIntegrationError("default_data_source_not_configured")
            return uid

    def metadata(self, uid):
        with self.session_factory() as session:
            row = session.get(DataSource, uid)
            if row is None:
                return None
            return DataSourceMetadata(uid=row.uid, class_type=row.class_type,
                display_name=row.display_name, status=row.status, storage_access_mode=row.storage_access_mode)

    def get(self, uid):
        with self.session_factory() as session:
            row = session.get(DataSource, uid)
            if row is None:
                raise DataSourceIntegrationError("data_source_not_available")
            return resolve_source(row, self.secret_resolver)

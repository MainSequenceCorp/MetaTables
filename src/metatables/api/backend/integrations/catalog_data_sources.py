"""Resolve registered sources through the runtime's injected CredentialStore."""

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from metatables.api.backend.integrations.credential_store import (
    UnavailableCredentialStore,
    bind_store,
    resolve_optional,
)
from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    DataSourceIntegrationError,
    DataSourceMetadata,
    MSSQLConnectionSettings,
    RuntimeDataSource,
    SQLiteConnectionSettings,
)
from metatables.api.backend.persistence.models import DataSource


class DatabaseConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    host: str = Field(min_length=1, max_length=255)
    database_name: str = Field(min_length=1, max_length=255)
    database_user: str = Field(min_length=1, max_length=255)
    password_secret_uid: UUID | None = None


class PostgreSQLConfiguration(DatabaseConfiguration):
    port: int = Field(default=5432, ge=1, le=65535)
    default_schema: str = Field(default="public", min_length=1, max_length=128)
    ssl_mode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = "require"
    tls_ca_secret_uid: UUID | None = None
    tls_certificate_secret_uid: UUID | None = None
    tls_key_secret_uid: UUID | None = None

    @model_validator(mode="after")
    def paired_client_tls(self):
        if bool(self.tls_certificate_secret_uid) != bool(self.tls_key_secret_uid):
            raise ValueError("Client TLS certificate and key Secret UIDs must be supplied together.")
        return self


class MySQLConfiguration(PostgreSQLConfiguration):
    port: int = Field(default=3306, ge=1, le=65535)
    default_schema: str = Field(default="", max_length=255)
    ssl_mode: Literal["disable", "require", "verify-ca", "verify-full"] = "verify-full"
    default_charset: Literal["utf8mb4", "utf8", "latin1", "ascii"] = "utf8mb4"

    @model_validator(mode="after")
    def database_is_schema(self):
        if self.default_schema and self.default_schema != self.database_name:
            raise ValueError("For MySQL, default_schema must equal database_name.")
        self.default_schema = self.database_name
        return self


class MSSQLConfiguration(DatabaseConfiguration):
    port: int = Field(default=1433, ge=1, le=65535)
    default_schema: str = Field(default="dbo", min_length=1, max_length=128)
    encrypt: bool = True
    trust_server_certificate: bool = False


SourceConfiguration = PostgreSQLConfiguration | MySQLConfiguration | MSSQLConfiguration
CONFIGURATION_MODELS = {
    "postgresql": PostgreSQLConfiguration,
    "timescale_db": PostgreSQLConfiguration,
    "mysql": MySQLConfiguration,
    "mssql": MSSQLConfiguration,
}


def parse_configuration(engine, values):
    try:
        model = CONFIGURATION_MODELS[engine]
    except KeyError as exc:
        raise DataSourceIntegrationError("unsupported_data_source_engine") from exc
    return model.model_validate(values)


def resolve_source(row, credentials=None, *, binding=None):
    credentials = credentials or UnavailableCredentialStore()
    (binding or RuntimeStorageBinding()).validate_source(row)
    if row.storage_access_mode == "disabled":
        raise DataSourceIntegrationError("data_source_runtime_access_disabled")
    if row.class_type == "sqlite":
        connection = SQLiteConnectionSettings(path=Path(row.configuration["path"]))
    elif row.class_type == "mssql":
        config = parse_configuration(row.class_type, row.configuration)
        connection = MSSQLConnectionSettings(
            host=config.host, port=config.port, database_name=config.database_name,
            database_user=config.database_user, default_schema=config.default_schema,
            password=resolve_optional(credentials, config.password_secret_uid, "database_password"), encrypt=config.encrypt,
            trust_server_certificate=config.trust_server_certificate,
        )
    else:
        config = parse_configuration(row.class_type, row.configuration)
        connection = ConnectionSettings(
            host=config.host, port=config.port, database_name=config.database_name,
            database_user=config.database_user, default_schema=config.default_schema,
            ssl_mode=config.ssl_mode, password=resolve_optional(credentials, config.password_secret_uid, "database_password"),
            tls_ca_certificate=resolve_optional(credentials, config.tls_ca_secret_uid, "tls_ca"),
            tls_client_certificate=resolve_optional(credentials, config.tls_certificate_secret_uid, "tls_certificate"),
            tls_client_key=resolve_optional(credentials, config.tls_key_secret_uid, "tls_key"),
            default_charset=getattr(config, "default_charset", None), connection_timezone=None,
        )
    return RuntimeDataSource(
        uid=row.uid, class_type=row.class_type, display_name=row.display_name, status=row.status,
        storage_access_mode=row.storage_access_mode,
        connection=connection,
    )


class CatalogDataSourceProvider:
    def __init__(self, session_factory, credentials=None, *, binding=None, session=None):
        self.session_factory = (lambda: nullcontext(session)) if session is not None else session_factory
        self.session = session
        self.credentials = credentials or UnavailableCredentialStore()
        self.binding = binding or RuntimeStorageBinding()

    def default_uid(self):
        with self.session_factory() as session:
            row = session.scalar(select(DataSource).where(DataSource.is_default.__eq__(True)))
            if row is None:
                raise DataSourceIntegrationError("default_data_source_not_configured")
            self.binding.validate_source(row)
            return row.uid

    def metadata(self, uid):
        with self.session_factory() as session:
            row = session.get(DataSource, uid)
            if row is None:
                return None
            self.binding.validate_source(row)
            return DataSourceMetadata(uid=row.uid, class_type=row.class_type,
                display_name=row.display_name, status=row.status, storage_access_mode=row.storage_access_mode,
                default_schema=row.configuration.get("default_schema", "public"),
                )

    def get(self, uid, *, purpose="runtime"):
        if purpose not in {"runtime", "relation_read", "relation_inspection"}:
            raise DataSourceIntegrationError("invalid_source_purpose")
        if purpose == "runtime":
            self.binding.require_execution_source(uid)
        with self.session_factory() as session:
            row = session.get(DataSource, uid)
            if row is None:
                raise DataSourceIntegrationError("data_source_not_available")
            source = resolve_source(row, bind_store(self.credentials, session), binding=self.binding)
            if self.session is not None and self.binding.source_uid == uid:
                from metatables.api.backend.backends.contracts import OperationContext
                from metatables.api.backend.backends.registry import engine_descriptor
                borrowed = engine_descriptor(source.class_type).borrow_request_transaction
                source = replace(source, operation_context=OperationContext(
                    source_uid=source.uid, owner='request' if borrowed else 'adapter',
                    session=self.session if borrowed else None))
            return source

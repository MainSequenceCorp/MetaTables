"""Adapt SDK resources to MetaTables storage admission; no platform transport."""

from uuid import UUID

from mainsequence.client import DataSource
from mainsequence.client.models_data_sources import DataSourceRuntimeError

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    DataSourceIntegrationError,
    DataSourceMetadata,
    RuntimeDataSource,
)


class SDKDataSourceProvider:
    def metadata(self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID):
        """Best-effort public display data; never request connection material."""
        try:
            source = DataSource.get_by_uid(str(uid))
            if UUID(str(source.uid)) != uid:
                return None
            for value, expected in (
                (source.organization_uid, organization_uid),
                (source.organization_environment_uid, environment_uid),
            ):
                if value is not None and UUID(str(value)) != expected:
                    return None
            return DataSourceMetadata(
                uid=uid,
                class_type=source.class_type,
                status=source.status,
                storage_access_mode=source.storage_access_mode,
                display_name=source.display_name,
                environment_name=source.organization_environment_name,
            )
        except Exception:
            # Display availability does not change local catalog authorization.
            return None

    def get(self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID) -> RuntimeDataSource:
        """Fetch current connection material after local resource authorization."""
        try:
            source = DataSource.get_runtime_connection(
                uid,
                expected_organization_uid=organization_uid,
                expected_environment_uid=environment_uid,
            )
        except DataSourceRuntimeError as exc:
            raise DataSourceIntegrationError(exc.code) from None
        if not CAPABILITIES <= source.capabilities.keys():
            raise DataSourceIntegrationError("invalid_data_source_capabilities")
        connection = source.connection

        def reveal(value):
            return value.get_secret_value() if value is not None else None

        settings = ConnectionSettings(
            host=connection.host,
            port=connection.port,
            database_name=connection.database_name,
            database_user=connection.database_user,
            password=reveal(connection.password),
            ssl_mode=connection.ssl_mode,
            default_schema=connection.default_schema,
            default_charset=connection.default_charset,
            connection_timezone=connection.connection_timezone,
            tls_ca_certificate=reveal(connection.tls_ca_certificate),
            tls_client_certificate=reveal(connection.tls_client_certificate),
            tls_client_key=reveal(connection.tls_client_key),
        )
        try:
            capabilities = DataSourceCapabilities(
                uid=source.uid,
                organization_uid=source.organization_uid,
                storage_access_mode=source.storage_access_mode,
                default_schema=connection.default_schema,
                enabled_capabilities=frozenset(
                    name for name in CAPABILITIES if source.capabilities[name]
                ),
            )
        except ValueError:
            raise DataSourceIntegrationError("invalid_data_source_capabilities") from None
        return RuntimeDataSource(
            uid=source.uid,
            organization_uid=source.organization_uid,
            environment_uid=source.environment_uid,
            class_type=source.class_type,
            status=source.status,
            capabilities=capabilities,
            connection=settings,
            display_name=source.display_name,
            environment_name=source.environment_name,
            extra_arguments=source.extra_arguments,
        )

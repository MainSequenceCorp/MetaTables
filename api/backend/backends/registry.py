"""The only registry that selects physical database implementations."""

from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

from api.backend.backends.catalog import PostgreSQLCatalog, SQLiteCatalog
from api.backend.backends.contracts import CatalogBackend, DatabaseBackend
from api.backend.backends.hosted import MSSQLCatalog, MySQLCatalog
from api.backend.backends.native import PostgreSQLBackend, SQLiteBackend, TimescaleBackend
from api.backend.backends.relational import MSSQLBackend, MySQLBackend
from api.backend.domain.data_source_rules import CAPABILITIES
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

EXTENSIONS = frozenset(
    {
        "supports_timescale_extension",
        "supports_hypertables",
        "supports_compression_policy",
        "supports_retention_policy",
    }
)
CORE = CAPABILITIES - EXTENSIONS - {"supports_postgresql_connection"}


@dataclass(frozen=True)
class EngineDescriptor:
    class_type: str
    dialect: str
    paramstyle: str
    factory: type | None
    catalog: CatalogBackend
    extensions: frozenset[str] = frozenset()
    borrow_request_transaction: bool = False

    @property
    def capabilities(self):
        return CORE | self.extensions if self.factory is not None else frozenset()

    @property
    def table_workflows(self):
        return self.factory is not None

    def validate_connection(self, source):
        from api.backend.backends.adapters.source_validation import validate_connection

        return validate_connection(source)


ENGINES = {
    "sqlite": EngineDescriptor(
        "sqlite",
        "sqlite",
        "named",
        SQLiteBackend,
        SQLiteCatalog(),
        borrow_request_transaction=True,
    ),
    "postgresql": EngineDescriptor(
        "postgresql",
        "postgresql",
        "pyformat",
        PostgreSQLBackend,
        PostgreSQLCatalog(),
        frozenset({"supports_postgresql_connection"}),
    ),
    "timescale_db": EngineDescriptor(
        "timescale_db",
        "postgresql",
        "pyformat",
        TimescaleBackend,
        PostgreSQLCatalog(),
        EXTENSIONS | {"supports_postgresql_connection"},
    ),
    "mysql": EngineDescriptor("mysql", "mysql", "pyformat", MySQLBackend, MySQLCatalog()),
    "mssql": EngineDescriptor("mssql", "mssql", "qmark", MSSQLBackend, MSSQLCatalog()),
}


def engine_descriptor(class_type):
    try:
        return ENGINES[class_type]
    except KeyError:
        raise DataSourceIntegrationError("unsupported_data_source_engine") from None


def backend_for(source) -> DatabaseBackend:
    context = getattr(source, "operation_context", None)
    if context is not None and context.source_uid != source.uid:
        raise DataSourceIntegrationError("operation_context_source_mismatch")
    bound = getattr(source, "_database_backend", None)
    if bound is None:
        descriptor = engine_descriptor(source.class_type)
        if descriptor.factory is None:
            raise DataSourceIntegrationError("data_source_workflows_unavailable")
        bound = descriptor.factory(source, descriptor)
        object.__setattr__(source, "_database_backend", bound)
    return bound


def backend_for_engine(candidate, *, workspace=None) -> DatabaseBackend:
    from api.backend.domain.data_source_rules import DataSourceCapabilities
    from api.backend.integrations.catalog_data_sources import resolve_source
    from api.backend.integrations.runtime_data_sources import (
        RuntimeDataSource,
        SQLiteConnectionSettings,
    )

    if workspace is not None:
        descriptor = engine_descriptor(candidate["class_type"])
        from pathlib import Path

        return backend_for(
            RuntimeDataSource(
                uid=workspace.data_source.uid,
                class_type="sqlite",
                status="AVAILABLE",
                display_name=candidate["display_name"],
                capabilities=DataSourceCapabilities(
                    uid=workspace.data_source.uid,
                    storage_access_mode="read_write",
                    default_schema="public",
                    enabled_capabilities=descriptor.capabilities,
                ),
                connection=SQLiteConnectionSettings(Path(candidate["configuration"]["path"])),
            )
        )
    row = SimpleNamespace(
        uid=uuid4(),
        **candidate,
        is_default=True,
        storage_access_mode="read_write",
        status="AVAILABLE",
    )
    return backend_for(resolve_source(row))

"""The only registry that selects physical database implementations."""

from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

from metatables.api.backend.backends.catalog import PostgreSQLCatalog, SQLiteCatalog
from metatables.api.backend.backends.contracts import CatalogBackend, DatabaseBackend
from metatables.api.backend.backends.hosted import MSSQLCatalog, MySQLCatalog
from metatables.api.backend.backends.native import (
    PostgreSQLBackend,
    SQLiteBackend,
    TimescaleBackend,
)
from metatables.api.backend.backends.relation_tables import (
    MSSQLRelations,
    MySQLRelations,
    PostgreSQLRelations,
    SQLiteRelations,
)
from metatables.api.backend.backends.relational import MSSQLBackend, MySQLBackend
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


@dataclass(frozen=True)
class EngineDescriptor:
    class_type: str
    dialect: str
    paramstyle: str
    factory: type
    catalog: CatalogBackend
    relation_adapter: type
    borrow_request_transaction: bool = False

    def validate_connection(self, source):
        from metatables.api.backend.backends.adapters.source_validation import validate_connection

        return validate_connection(source)


ENGINES = {
    "sqlite": EngineDescriptor(
        "sqlite",
        "sqlite",
        # Positional: named parameters make preparing a statement quadratic (#121).
        "qmark",
        SQLiteBackend,
        SQLiteCatalog(),
        SQLiteRelations,
        borrow_request_transaction=True,
    ),
    "postgresql": EngineDescriptor(
        "postgresql",
        "postgresql",
        "pyformat",
        PostgreSQLBackend,
        PostgreSQLCatalog(),
        PostgreSQLRelations,
    ),
    "timescale_db": EngineDescriptor(
        "timescale_db",
        "postgresql",
        "pyformat",
        TimescaleBackend,
        PostgreSQLCatalog(),
        PostgreSQLRelations,
    ),
    "mysql": EngineDescriptor("mysql", "mysql", "pyformat", MySQLBackend, MySQLCatalog(), MySQLRelations),
    "mssql": EngineDescriptor("mssql", "mssql", "qmark", MSSQLBackend, MSSQLCatalog(), MSSQLRelations),
}


def engine_descriptor(class_type):
    try:
        return ENGINES[class_type]
    except KeyError as exc:
        raise DataSourceIntegrationError("unsupported_data_source_engine") from exc


def backend_for(source) -> DatabaseBackend:
    context = getattr(source, "operation_context", None)
    if context is not None and context.source_uid != source.uid:
        raise DataSourceIntegrationError("operation_context_source_mismatch")
    bound = getattr(source, "_database_backend", None)
    if bound is None:
        descriptor = engine_descriptor(source.class_type)
        bound = descriptor.factory(source, descriptor)
        object.__setattr__(source, "_database_backend", bound)
    return bound


def backend_for_engine(candidate, credentials=None, *, workspace=None) -> DatabaseBackend:
    from metatables.api.backend.integrations.catalog_data_sources import resolve_source
    from metatables.api.backend.integrations.runtime_data_sources import (
        RuntimeDataSource,
        SQLiteConnectionSettings,
    )

    if workspace is not None:
        from pathlib import Path

        return backend_for(
            RuntimeDataSource(
                uid=workspace.data_source.uid,
                class_type="sqlite",
                status="AVAILABLE",
                display_name=candidate["display_name"],
                storage_access_mode="read_write",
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
    return backend_for(resolve_source(row, credentials))

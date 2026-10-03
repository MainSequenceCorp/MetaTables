"""One runtime policy for the catalog and every resolved physical source."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

if TYPE_CHECKING:
    from metatables.api.backend.integrations.local_workspace import LocalWorkspace


class RuntimeBindingError(DataSourceIntegrationError):
    def __init__(self, code="runtime_storage_binding_mismatch"):
        super().__init__(code)


@dataclass(frozen=True)
class RuntimeStorageBinding:
    catalog_url: str | None = field(default=None, repr=False)
    workspace: "LocalWorkspace | None" = None

    source_uid: UUID | None = None
    source_configuration: dict | None = field(default=None, repr=False)

    def require_execution_source(self, uid) -> None:
        if self.source_uid is not None and uid != self.source_uid:
            raise RuntimeBindingError('data_source_not_selected_runtime')

    def validate_source(self, row) -> None:
        if row.uid == self.source_uid and (row.configuration != self.source_configuration
                or not row.is_default or row.status != "AVAILABLE" or row.storage_access_mode != "read_write"):
            raise RuntimeBindingError()

        if self.workspace is None:
            if row.class_type not in {"postgresql", "timescale_db", "mysql", "mssql"}:
                raise RuntimeBindingError("hosted_runtime_rejects_local_storage")
            return
        expected = self.workspace
        # Remote registrations share the local catalog. Execution still admits
        # only the selected SQLite source through require_execution_source.
        if row.class_type in {"postgresql", "timescale_db", "mysql", "mssql"} and row.uid != expected.data_source.uid and not row.is_default:
            from metatables.api.backend.integrations.catalog_data_sources import parse_configuration
            try:
                parse_configuration(row.class_type, row.configuration)
            except ValueError as exc:
                raise RuntimeBindingError() from exc
            return
        path = row.configuration.get("path") if isinstance(row.configuration, dict) else None
        if (
            row.uid != expected.data_source.uid
            or row.class_type != "sqlite"
            or not isinstance(path, str)
            or not Path(path).is_absolute()
            or Path(path).resolve() != expected.tables_path.resolve()
            or not row.is_default
            or row.storage_access_mode != "read_write"
            or row.status != "AVAILABLE"
        ):
            raise RuntimeBindingError()

    def require_source_management(self, row=None) -> None:
        if self.workspace is not None and row is not None and row.class_type == "sqlite":
            raise RuntimeBindingError("local_data_source_is_runtime_managed")

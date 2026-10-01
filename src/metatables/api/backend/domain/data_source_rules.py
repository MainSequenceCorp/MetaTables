"""DataSource storage access constraints; user authorization belongs to grants."""

from typing import Literal

StorageAccessMode = Literal["read_write", "read_only", "disabled"]
DataSourceAccess = Literal["read", "write"]


class DataSourceAdmissionError(ValueError):
    def __init__(self, code: str, message: str, *, status_code: int, field: str = "data_source"):
        super().__init__(message)
        self.code, self.status_code, self.field = code, status_code, field


def require_data_source_access(source, *, access: DataSourceAccess) -> None:
    """Respect an administrator's disabled/read-only connection setting."""
    if access not in ("read", "write"):
        raise ValueError("access must be read or write")
    if source.storage_access_mode == "disabled":
        raise DataSourceAdmissionError(
            "data_source_runtime_access_disabled",
            "The selected data source is disabled for runtime reads and writes.",
            status_code=403,
        )
    if source.storage_access_mode not in ("read_write", "read_only"):
        raise ValueError("Unknown storage_access_mode")
    if access == "write" and source.storage_access_mode != "read_write":
        raise DataSourceAdmissionError(
            "data_source_write_blocked",
            "The selected data source is configured as read-only; storage writes are blocked.",
            status_code=403,
        )

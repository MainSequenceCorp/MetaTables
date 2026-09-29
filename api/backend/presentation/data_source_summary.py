"""Secret-free DataSource summaries for the shared Command Center summary view."""
from datetime import timezone
from typing import Any

from pydantic import BaseModel, Field

from api.backend.integrations.catalog_data_sources import capabilities_for


class SummaryEntity(BaseModel):
    id: str
    type: str = "data_source"
    title: str


class SummaryBadge(BaseModel):
    key: str
    label: str
    tone: str = "secondary"


class SummaryField(BaseModel):
    key: str
    label: str
    value: Any
    kind: str = "text"
    icon: str | None = None
    meta: str | None = None


class SummaryStat(BaseModel):
    key: str
    label: str
    display: str
    value: Any = None
    kind: str = "text"
    info: str | None = None


class DataSourceSummary(BaseModel):
    entity: SummaryEntity
    badges: list[SummaryBadge]
    inline_fields: list[SummaryField]
    highlight_fields: list[SummaryField]
    stats: list[SummaryStat]
    summary_warning: str | None = None
    extensions: dict = Field(default_factory=dict)


ENGINE_LABELS = {"sqlite": "SQLite", "postgresql": "PostgreSQL", "timescale_db": "TimescaleDB",
                 "mysql": "MySQL", "mssql": "SQL Server"}
ACCESS_LABELS = {"read_write": "Read/write", "read_only": "Read-only", "disabled": "Disabled"}


def data_source_summary(row, actor, binding):
    """Project only stored metadata; opening a detail view never resolves credentials."""
    binding.validate_source(row)
    show_configuration = actor.is_admin and row.class_type != "sqlite"
    runtime_managed = row.uid == binding.source_uid or binding.workspace is not None
    access = ACCESS_LABELS.get(row.storage_access_mode, row.storage_access_mode)
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    badges = [
        SummaryBadge(key="status", label=row.status.replace("_", " ").title(),
                     tone="success" if row.status == "AVAILABLE" else "danger" if row.status == "FAILED" else "secondary"),
        SummaryBadge(key="storage_access_mode", label=access,
                     tone="success" if row.storage_access_mode == "read_write" else "warning"),
    ]
    if runtime_managed:
        badges.append(SummaryBadge(key="runtime", label="Runtime DataSource", tone="primary"))
    elif row.is_default:
        badges.append(SummaryBadge(key="default", label="Default", tone="primary"))
    inline = [
        SummaryField(key="class_type", label="Class Type", value=ENGINE_LABELS.get(row.class_type, row.class_type), icon="server"),
        SummaryField(key="storage_access_mode", label="Storage Access", value=access),
        SummaryField(key="uid", label="UID", value=str(row.uid), kind="code", icon="fingerprint"),
        SummaryField(key="creation_date", label="Creation Date", value=created.strftime("%Y-%m-%d %H:%M UTC"),
                     kind="datetime", meta=created.isoformat(), icon="calendar"),
    ]
    highlights = []
    # Match the detail record's admin-only configuration visibility. Local
    # SQLite paths and credential references never enter this summary.
    if show_configuration:
        fields = [
            ("database_name", "Database Name", "code", "database"),
            ("host", "Host", "text", "globe"),
            ("port", "Port", "text", "server"),
            ("default_schema", "Default Schema", "code", "database"),
        ]
        for key, label, kind, icon in fields:
            value = row.configuration.get(key)
            if value not in (None, ""):
                highlights.append(SummaryField(key=key, label=label, value=value, kind=kind, icon=icon))
    return DataSourceSummary(
        entity=SummaryEntity(id=str(row.uid), title=row.display_name),
        badges=badges, inline_fields=inline, highlight_fields=highlights,
        stats=[SummaryStat(key="current_used_storage", label="Current Used Database Size",
                           display="Not measured", info="Storage usage is not collected by this API.")],
        extensions={"runtime_managed": runtime_managed,
                    "table_workflows_supported": "supports_schema_migrations" in capabilities_for(row.class_type)},
    )

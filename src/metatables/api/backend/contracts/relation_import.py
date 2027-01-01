"""Validated public import and bounded-read commands; no SQL input surface."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DiscoveredRelation(BaseModel):
    name: str
    relation_kind: Literal["table", "view"]
    meta_table_uid: UUID | None
    importable: bool
    blocked_reason: str | None = None


class RelationDiscovery(BaseModel):
    data_source_uid: UUID
    physical_schema: str
    relations: list[DiscoveredRelation]


class ImportRelations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_source_uid: UUID
    physical_schema: str | None = Field(default=None, max_length=128)
    relation_names: list[str] | None = Field(default=None, min_length=1, max_length=200)
    exclude_relation_names: list[str] = Field(default_factory=list, max_length=200)
    include_views: bool = True
    follow_foreign_keys: bool = True
    refresh_existing: bool = True
    dry_run: bool = True
    strict: bool = True

    @field_validator("relation_names", "exclude_relation_names")
    @classmethod
    def names(cls, values):
        if values is not None and any(
            not name or len(name) > 128 or "\x00" in name for name in values
        ):
            raise ValueError("Relation names must contain 1–128 non-NUL characters")
        return list(dict.fromkeys(values)) if values is not None else None


class RelationFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "is_null"] = "eq"
    value: Any = None


class RelationOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    direction: Literal["asc", "desc"] = "asc"


class ReadRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    columns: list[str] | None = Field(default=None, min_length=1, max_length=256)
    filters: list[RelationFilter] = Field(default_factory=list, max_length=50)
    order_by: list[RelationOrder] = Field(default_factory=list, max_length=20)
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0, le=1000000)
    statement_timeout_ms: int = Field(default=15000, ge=1, le=60000)


class ImportedRelation(BaseModel):
    name: str
    relation_kind: Literal["table", "view"] | None
    status: Literal["would_create", "would_update", "created", "updated", "unchanged", "failed"]
    meta_table_uid: UUID | None
    error: str | None = None
    read_status: Literal["available", "unavailable"] | None = None


class ImportResult(BaseModel):
    data_source_uid: UUID
    physical_schema: str
    namespace: str | None  # The schema the relations are in; none on SQLite (ADR 0042).
    dry_run: bool
    committed: bool
    ok: bool
    relations: list[ImportedRelation]
    warnings: list[dict[str, str]]
    stale: list[dict[str, str]]
    counts: dict[str, int]


class RelationRows(BaseModel):
    rows: list[dict[str, Any]]
    columns: list[str]
    has_more: bool
    limit: int
    offset: int

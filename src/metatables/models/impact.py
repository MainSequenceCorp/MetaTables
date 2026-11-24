"""Records for cascade deletes and the impact pre-flight (ADR 0016)."""

from __future__ import annotations

from typing import Any, Literal

from mainsequence.client.base import BasePydanticModel
from mainsequence.client.value_sets import OpenValueSet
from pydantic import Field, field_validator

from metatables.models.payloads import MetaTableManagementMode


class MetaTableCascadeDeleteRequest(BasePydanticModel):
    confirm_cascade_delete: Literal[True] = Field(
        ...,
        description="Explicit confirmation required for destructive cascade deletion.",
    )
    delete_referencing_meta_tables: bool = Field(
        default=True,
        description="Delete MetaTables that reference the selected MetaTable.",
    )
    delete_referencing_time_index_meta_tables: bool = Field(
        default=True,
        description="Delete TimeIndexMetaTables that reference the selected MetaTable.",
    )
    override_schema_management_protection: bool = Field(
        default=False,
        description=(
            "Explicitly allow deletion of Alembic-managed MetaTables. The backend "
            "requires an edit grant on every affected table; table protection remains enforced."
        ),
    )

    @field_validator("confirm_cascade_delete", mode="before")
    @classmethod
    def _require_explicit_confirmation(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("confirm_cascade_delete must be explicitly set to true.")
        return value


class MetaTableCascadeDeletedMetaTable(BasePydanticModel):
    meta_table_uid: str
    physical_schema: str | None = None
    physical_table_name: str | None = None
    management_mode: OpenValueSet[MetaTableManagementMode]
    physical_table_drop_scheduled: bool
    physical_table_drop_cascade: bool
    schema_management_protection_overridden: bool


class MetaTableCascadeDeletedTimeIndexMetaTable(BasePydanticModel):
    type: Literal["meta_table"]
    table_kind: Literal["time_indexed"]
    time_indexed: Literal[True]
    uid: str
    identifier: str | None = None
    namespaces: list[str] = Field(default_factory=list)
    physical_schema: str | None = None
    physical_table_name: str | None = None


class MetaTableCascadeDeleteResponse(BasePydanticModel):
    ok: Literal[True]
    action: Literal["delete_with_cascade"]
    root_meta_table_uid: str
    deleted_meta_tables: list[MetaTableCascadeDeletedMetaTable]
    deleted_time_index_meta_tables: list[MetaTableCascadeDeletedTimeIndexMetaTable]
    deleted_meta_table_count: int = Field(..., ge=0)
    deleted_time_index_meta_table_count: int = Field(..., ge=0)
    blocking_edges: list[dict[str, Any]]


MetaTableImpactAction = Literal["delete_rows", "update_keys", "drop_table"]


class MetaTableImpactNode(BasePydanticModel):
    """A table, unregistered relation, update or opaque hidden table in an impact graph."""

    id: str
    type: OpenValueSet[Literal["meta_table", "relation", "update", "hidden"]]
    uid: str | None = None
    identifier: str | None = None
    namespaces: list[str] = Field(default_factory=list)
    table_kind: str | None = None
    physical_schema: str | None = None
    physical_table_name: str | None = None
    output_table_uid: str | None = None
    effects: list[str] = Field(
        default_factory=list,
        description="What the action does here: drop, delete, update or input_changed.",
    )
    can_write: bool | None = Field(
        default=None,
        description="Whether the caller may write this table; None for updates.",
    )


class MetaTableImpactEdge(BasePydanticModel):
    """Points from the dependent (referencing table or reading update) to what it depends on."""

    source: str
    target: str
    kind: OpenValueSet[Literal["foreign_key", "alembic_version", "reads"]]
    effect: str = Field(
        ...,
        description=(
            "cascade_delete, cascade_update, set_null, set_default, restrict "
            "(fails while referencing rows exist), drop or reads."
        ),
    )
    name: str | None = None
    on_delete: str | None = None
    on_update: str | None = None


class MetaTableImpactBlocker(BasePydanticModel):
    code: str
    message: str
    node: str | None = None


class MetaTableImpact(BasePydanticModel):
    """The API's answer to what an action reaches and whether the caller may run it."""

    root_uid: str
    action: MetaTableImpactAction
    allowed: bool
    nodes: list[MetaTableImpactNode]
    edges: list[MetaTableImpactEdge]
    blockers: list[MetaTableImpactBlocker]

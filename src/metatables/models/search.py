"""Records returned by table search (ADR 0018)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from metatables.models.meta_table import MetaTable


class TableMetaData(BaseModel):
    identifier: str | None = Field(
        default=None,
        description=(
            "Optional logical MetaTable identifier. Non-empty values are "
            "unique per catalog."
        ),
    )
    description: str | None = None


class TableSearchHit(BaseModel):
    """One ranked table; ``matched_columns`` are the columns whose name or logical name matched."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    table: MetaTable
    score: float
    matched_columns: list[str] = Field(default_factory=list)


class TableSearchResult(BaseModel):
    """Hits in rank order; ``semantic`` is false while ranking used keywords only."""

    q: str
    semantic: bool
    hits: list[TableSearchHit] = Field(default_factory=list)

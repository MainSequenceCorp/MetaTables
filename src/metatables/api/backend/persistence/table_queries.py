"""Permission-filtered catalog reads for future API and agent transports."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.memberships import in_namespace
from metatables.api.backend.persistence.models import MetaTable, MetaTableColumn


@dataclass(frozen=True)
class TablePage:
    count: int
    results: tuple[MetaTable, ...]


def _literal_search_pattern(value: str) -> str:
    escaped = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class TableQueryRepository:
    """Return only rows authorized by the local SQL predicate."""

    def __init__(self, session: Session):
        self.session = session

    def column_types(self, *, table_uid: UUID, names: Sequence[str]) -> dict[str, str]:
        """The catalog data types of a table's columns ``names``; no query for no names."""
        if not names:
            return {}
        return dict(self.session.execute(
            select(MetaTableColumn.name, MetaTableColumn.data_type).where(
                MetaTableColumn.meta_table_uid == table_uid, MetaTableColumn.name.in_(names)
            )
        ).all())

    def get_visible(
        self, *, table_uid: UUID, actor: TrustedActorFacts, action: str = "tables.get"
    ) -> MetaTable | None:
        return self.session.scalar(
            select(MetaTable).where(
                MetaTable.uid == table_uid,
                GrantRepository.table_access_predicate(actor, action),
            )
        )

    def list_visible(
        self,
        *,
        actor: TrustedActorFacts,
        limit: int = 100,
        offset: int = 0,
        kind: str | None = None,
        namespace_uid: UUID | None = None,
        search: str | None = None,
    ) -> TablePage:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise CatalogInvariantError("limit must be an integer between 1 and 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise CatalogInvariantError("offset must be a nonnegative integer")
        if kind is not None and kind not in ("relational", "time_index"):
            raise CatalogInvariantError("Unknown MetaTable kind")
        if namespace_uid is not None and not isinstance(namespace_uid, UUID):
            raise CatalogInvariantError("namespace_uid must be a UUID")
        if search is not None and not isinstance(search, str):
            raise CatalogInvariantError("search must be a string")
        criteria = [GrantRepository.table_access_predicate(actor)]
        if kind is not None:
            criteria.append(MetaTable.kind == kind)
        if namespace_uid is not None:
            criteria.append(in_namespace(namespace_uid))
        if search:
            term = search.strip()
            if term:
                pattern = _literal_search_pattern(term)
                matches = [
                    func.lower(MetaTable.identifier).like(pattern, escape="\\"),
                    func.lower(MetaTable.physical_table_name).like(pattern, escape="\\"),
                ]
                try:
                    matches.append(MetaTable.uid == UUID(term))
                except ValueError:
                    pass
                criteria.append(or_(*matches))
        count = self.session.scalar(select(func.count()).select_from(MetaTable).where(*criteria))
        results = tuple(
            self.session.scalars(
                select(MetaTable)
                .where(*criteria)
                .order_by(MetaTable.physical_table_name, MetaTable.uid)
                .limit(limit)
                .offset(offset)
            )
        )
        return TablePage(count=count or 0, results=results)

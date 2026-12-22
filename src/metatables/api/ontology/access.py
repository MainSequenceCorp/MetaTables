"""Map Auto Ontology's results to MetaTables by physical name, and keep what the caller may see.

Auto Ontology returns its own identifiers. The shared key is the physical schema and
table name (ADR 0038). A name that matches no MetaTable, or more than one, is dropped.
"""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def _key(schema: str, table: str) -> tuple[str, str]:
    return (schema or "").strip().lower(), (table or "").strip().lower()


class VisibleTables:
    """The caller's visible tables with the given physical names."""

    def __init__(self, session: Session, actor: TrustedActorFacts, names: set[str]):
        names = {n.strip().lower() for n in names if n and n.strip()}
        rows = list(session.scalars(select(MetaTable).where(
            func.lower(MetaTable.physical_table_name).in_(names),
            GrantRepository.table_access_predicate(actor, "tables.get"),
        ))) if names else []
        self._by_key: dict[tuple[str, str], list[MetaTable]] = {}
        self._by_name: dict[str, list[MetaTable]] = {}
        for row in rows:
            self._by_key.setdefault(_key(row.physical_schema, row.physical_table_name), []).append(row)
            self._by_name.setdefault(row.physical_table_name.lower(), []).append(row)

    def find(self, schema: str, table: str) -> MetaTable | None:
        """The one visible table with this name. A table registered without a schema
        lives in the engine's default one, so it matches whatever schema is named."""
        wanted = (schema or "").strip().lower()
        named = self._by_name.get((table or "").strip().lower(), [])
        if len(named) == 1:
            own = named[0].physical_schema.lower()
            return named[0] if not wanted or own in ("", wanted) else None
        exact = self._by_key.get(_key(schema, table), [])
        return exact[0] if len(exact) == 1 else None


def tables_in_sql(session: Session, actor: TrustedActorFacts, sql: str) -> list[MetaTable] | None:
    """The visible tables a statement names, or None when it names one the caller cannot see.

    No SQL is parsed: every identifier in the text is compared with the physical table
    names in the catalog. A column that shares the name of a hidden table withholds the
    statement, which errs on the side of the hidden table.
    """
    words = {w.lower() for w in _IDENTIFIER.findall(sql or "")}
    if not words:
        return []
    named = list(session.execute(select(MetaTable.uid, MetaTable.physical_table_name).where(
        func.lower(MetaTable.physical_table_name).in_(words))))
    if not named:
        return []
    visible = list(session.scalars(select(MetaTable).where(
        MetaTable.uid.in_([uid for uid, _name in named]),
        GrantRepository.table_access_predicate(actor, "tables.get"),
    )))
    if len(visible) != len(named):
        return None
    return visible

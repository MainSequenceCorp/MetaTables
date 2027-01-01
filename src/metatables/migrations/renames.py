"""Which tables a provider's revisions rename, so a rename keeps its MetaTable (ADR 0037).

The catalog records, for each table, the revision its binding was last finalized at. The
revisions after that one are replayed offline, as ``alembic upgrade --sql`` runs them, and
their renames carry the table's name forward. A revision the replay cannot follow makes
the fate of every table still alive at that point unknown, never guessed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .history import RevisionHistory, TableEvent, schema_key


@dataclass(frozen=True)
class Fate:
    """A table's name after some revisions: ``None`` once dropped, ``lost`` when unknown.

    ``columns`` maps each of the table's columns those revisions renamed to its last name;
    a column they drop, or one they add, is not in it.
    """

    name: str | None
    lost: str | None = None
    revision: str | None = None  # the revision of the last rename or drop it went through
    columns: Mapping[str, str] = field(default_factory=dict)


def recorded_heads(revision: str | None) -> tuple[str, ...]:
    """The heads a catalog ``alembic_revision`` names; finalization joins them with commas."""
    return tuple(sorted(part for part in (revision or "").split(",") if part))


class Revisions:
    """A provider's revision scripts, and what they do to table names."""

    def __init__(self, script: Any, target_metadata: Any = None, config: Any = None, *,
                 sqlite_namespaces: Iterable[str] = ()) -> None:
        self.script = script
        self._sqlite_namespaces = tuple(sqlite_namespaces)
        self._target_metadata = target_metadata
        self._config = config
        self._applied: dict[tuple[str, ...], frozenset[str] | None] = {}
        # Base to heads: a revision always comes after the ones it depends on.
        self._order = [revision.revision for revision in reversed(list(script.walk_revisions()))]

    @property
    def heads(self) -> tuple[str, ...]:
        return tuple(sorted(self.script.get_heads()))

    def applied(self, heads: Sequence[str]) -> frozenset[str] | None:
        """Each head and every revision below it; ``None`` when the scripts lack a head."""
        key = tuple(sorted(heads))
        if key not in self._applied:
            seen: set[str] = set()
            stack = list(key)
            try:
                while stack:
                    revision = self.script.get_revision(stack.pop())
                    if revision is not None and revision.revision not in seen:
                        seen.add(revision.revision)
                        stack.extend(revision._all_down_revisions)
            except Exception:  # an id the scripts do not have
                self._applied[key] = None
            else:
                self._applied[key] = frozenset(seen)
        return self._applied[key]

    def events(self, revisions: Iterable[str], *, downgrade: bool = False) -> list[TableEvent]:
        """The table events of ``revisions``, in the order a run applies them."""
        return self.replay(revisions, downgrade=downgrade).table_events

    def replay(self, revisions: Iterable[str], *, downgrade: bool = False) -> RevisionHistory:
        wanted = set(revisions)
        order = [name for name in self._order if name in wanted]
        if downgrade:
            order.reverse()
        if not order:
            return RevisionHistory(None)
        return RevisionHistory(
            self.script, self._target_metadata, self._config,
            revisions=[self.script.get_revision(name) for name in order], downgrade=downgrade,
            sqlite_namespaces=self._sqlite_namespaces,
        )

    def between(self, recorded: str | None, heads: Sequence[str], *,
                downgrade: bool = False) -> frozenset[str] | None:
        """The revisions a run from ``recorded`` to ``heads`` applies (or reverts)."""
        start, end = self.applied(recorded_heads(recorded)), self.applied(heads)
        if start is None or end is None:
            return None
        return start - end if downgrade else end - start


def follow(events: Sequence[TableEvent], schema: str | None, name: str,
           revisions: frozenset[str] | None) -> Fate:
    """What ``revisions`` make of the table ``name``: its later name, or that it was dropped."""
    if revisions is None:
        return Fate(name, lost="the catalog records a revision the provider's scripts do not have")
    key, last = schema_key(schema), None
    columns: dict[str, str | None] = {}  # a column the table had -> its name now, None once dropped
    for event in events:
        if event.revision not in revisions:
            continue
        if event.kind == "lost":
            return Fate(name, lost=event.reason, revision=event.revision)
        if event.schema == key and event.name == name:
            if event.kind == "drop":
                return Fate(None, revision=event.revision)
            if event.kind in ("rename_column", "drop_column"):
                original = _original_column(columns, str(event.column))
                if original is not None:
                    columns[original] = event.new_name if event.kind == "rename_column" else None
                continue
            name, last = str(event.new_name), event.revision
    renamed = {old: new for old, new in columns.items() if new is not None and new != old}
    return Fate(name, revision=last, columns=renamed)


def _original_column(columns: Mapping[str, str | None], name: str) -> str | None:
    """The column the table had that is now called ``name``; None for one added since."""
    for original, current in columns.items():
        if current == name:
            return original
    return None if name in columns else name


def former_names(events: Sequence[TableEvent], schema: str | None, name: str) -> list[str]:
    """Every name a rename in ``events`` carried, directly or through others, to ``name``."""
    key, names, found = schema_key(schema), {name}, []
    for event in reversed(events):
        if event.kind == "rename" and event.schema == key and event.new_name in names:
            if event.name not in names:
                found.append(str(event.name))
            names.add(str(event.name))
    return found


def unfollowed(events: Sequence[TableEvent]) -> bool:
    return any(event.kind == "lost" for event in events)

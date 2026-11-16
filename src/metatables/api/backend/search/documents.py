"""One search document per table, built only from that table's own catalog metadata.

The document never names another table: a foreign key's target may be hidden from
the reader, and the stored document is shared by every caller (ADR 0018).
"""

from __future__ import annotations

import hashlib
import re
import weakref
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import column as sa_column
from sqlalchemy import inspect, select
from sqlalchemy import table as sa_table
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.models import (
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableLabel,
    MetaTableNamespace,
    Namespace,
    TimeIndexTable,
)

# Characters per embedded chunk; stays inside the model's 512-token window.
CHUNK_CHARS = 1200
_BATCH = 500
_COLUMN = re.compile(r"^(?P<name>.+?) \((?P<meta>[^()]*)\)(?:: (?P<text>.*))?$")


def _clean(value) -> str:
    return " ".join(str(value or "").split())


def _sentences(*parts) -> str:
    cleaned = (_clean(part) for part in parts)
    return " ".join(part if part[-1] in ".!?" else part + "." for part in cleaned if part)


def column_line(column) -> str:
    meta = _clean(column.data_type) or "unknown"
    logical = _clean(column.logical_name)
    if logical and logical != column.name:
        meta += f", logical name {logical}"
    if (getattr(column, "contract_fragment", None) or {}).get("encryption"):
        meta += ", encrypted: values cannot be read or compared in SQL"
    text = _sentences(column.label, column.description)
    return f"{column.name} ({meta})" + (f": {text}" if text else "")


def render_document(table, *, namespaces: Sequence = (), labels: Sequence[str] = (),
                    time_index=None, columns: Sequence = ()) -> str:
    """Render the fixed ``# Table``/``# Namespace``/``# Columns`` layout; empty fields are left out.

    A table in several namespaces (ADR 0028) lists each one's name and description in
    the one ``# Namespace`` section, ordered by name.
    """
    physical = (f"{table.physical_schema}.{table.physical_table_name}"
                if table.physical_schema else table.physical_table_name)
    lines = ["# Table"]
    for key, value in (("Identifier", table.identifier), ("Physical table", physical),
                       ("Description", table.description), ("Labels", ", ".join(labels))):
        if _clean(value):
            lines.append(f"{key}: {_clean(value)}")
    if time_index is not None:
        cadence = f", cadence {_clean(time_index.cadence)}" if _clean(time_index.cadence) else ""
        lines.append(f"Time index: {time_index.time_index_name}{cadence}")
    if namespaces:
        lines += ["", "# Namespace"]
        for namespace in namespaces:
            lines.append(f"Name: {namespace.name}")
            if _clean(namespace.description):
                lines.append(f"Description: {_clean(namespace.description)}")
    if columns:
        lines += ["", "# Columns", *(column_line(column) for column in columns)]
    return "\n".join(lines)


def document_hash(document: str) -> str:
    return hashlib.sha256(document.encode()).hexdigest()


def _batches(values: Sequence) -> Iterable[list]:
    for start in range(0, len(values), _BATCH):
        yield list(values[start:start + _BATCH])


_membership_engines: "weakref.WeakSet" = weakref.WeakSet()
# The single column that held a table's namespace before the membership table.
_LEGACY_TABLE = sa_table("meta_table", sa_column("uid"), sa_column("namespace_uid"))


def _namespaces_of(session, keys) -> dict:
    """Each table's namespaces, ordered by name.

    The search migration builds documents on a catalog that predates the membership
    table (ADR 0028), where a table has one ``namespace_uid`` column instead.
    """
    connection = session.connection() if isinstance(session, Session) else session
    engine = connection.engine
    found = defaultdict(list)
    if engine not in _membership_engines:
        if inspect(connection).has_table(MetaTableNamespace.__tablename__):
            _membership_engines.add(engine)
        else:
            for uid, name, description in session.execute(
                select(_LEGACY_TABLE.c.uid, Namespace.name, Namespace.description)
                .join(Namespace, Namespace.uid == _LEGACY_TABLE.c.namespace_uid)
                .where(_LEGACY_TABLE.c.uid.in_(keys))
            ):
                found[uid].append(_NamespaceText(name, description))
            return found
    for uid, name, description in session.execute(
        select(MetaTableNamespace.meta_table_uid, Namespace.name, Namespace.description)
        .join(Namespace, Namespace.uid == MetaTableNamespace.namespace_uid)
        .where(MetaTableNamespace.meta_table_uid.in_(keys))
        .order_by(Namespace.name, Namespace.uid)
    ):
        found[uid].append(_NamespaceText(name, description))
    return found


@dataclass(frozen=True)
class _NamespaceText:
    name: str
    description: str | None


def build_documents(session: Session, table_uids: Iterable[UUID]) -> dict[UUID, str]:
    """Build documents for existing tables; selects named columns so migrations can reuse it."""
    uids = list(dict.fromkeys(table_uids))
    result: dict[UUID, str] = {}
    for batch in _batches(uids):
        tables = {row.uid: row for row in session.execute(select(
            MetaTable.uid, MetaTable.identifier, MetaTable.physical_schema,
            MetaTable.physical_table_name, MetaTable.description,
        ).where(MetaTable.uid.in_(batch)))}
        if not tables:
            continue
        keys = list(tables)
        namespaces = _namespaces_of(session, keys)
        labels = defaultdict(list)
        for uid, name in session.execute(
            select(MetaTableLabel.meta_table_uid, Label.name)
            .join(Label, Label.uid == MetaTableLabel.label_uid)
            .where(MetaTableLabel.meta_table_uid.in_(keys))
            .order_by(Label.name)
        ):
            labels[uid].append(name)
        time_indexes = {row.meta_table_uid: row for row in session.execute(select(
            TimeIndexTable.meta_table_uid, TimeIndexTable.time_index_name, TimeIndexTable.cadence,
        ).where(TimeIndexTable.meta_table_uid.in_(keys)))}
        columns = defaultdict(list)
        for row in session.execute(select(
            MetaTableColumn.meta_table_uid, MetaTableColumn.name, MetaTableColumn.data_type,
            MetaTableColumn.logical_name, MetaTableColumn.label, MetaTableColumn.description,
            MetaTableColumn.contract_fragment,
        ).where(MetaTableColumn.meta_table_uid.in_(keys)).order_by(
            MetaTableColumn.ordinal_position, MetaTableColumn.name,
        )):
            columns[row.meta_table_uid].append(row)
        for uid, table in tables.items():
            result[uid] = render_document(
                table, namespaces=namespaces[uid], labels=labels[uid],
                time_index=time_indexes.get(uid), columns=columns[uid],
            )
    return result


@dataclass(frozen=True)
class ParsedDocument:
    table_lines: tuple[str, ...]
    namespace_lines: tuple[str, ...]
    columns: tuple[tuple[str, str], ...]  # (column name, rendered line)


def parse_document(document: str) -> ParsedDocument:
    section, table, namespace, columns = None, [], [], []
    for line in document.splitlines():
        if line.startswith("# "):
            section = line[2:].strip()
        elif not line.strip():
            continue
        elif section == "Table":
            table.append(line)
        elif section == "Namespace":
            namespace.append(line)
        elif section == "Columns":
            match = _COLUMN.match(line)
            columns.append((match["name"] if match else line, line))
    return ParsedDocument(tuple(table), tuple(namespace), tuple(columns))


def field_value(line: str) -> str:
    _key, separator, value = line.partition(": ")
    return value if separator else line


def document_chunks(document: str, max_chars: int = CHUNK_CHARS) -> list[str]:
    """Chunk 0 holds the table and namespace; each later chunk repeats the table header."""
    parsed = parse_document(document)
    first = ["# Table", *parsed.table_lines]
    if parsed.namespace_lines:
        first += ["", "# Namespace", *parsed.namespace_lines]
    chunks = ["\n".join(first)]
    header = [line for line in parsed.table_lines if line.startswith(("Identifier: ", "Description: "))]
    if not header:
        header = [line for line in parsed.table_lines if line.startswith("Physical table: ")]
    base = "\n".join([*header, "", "# Columns"])
    current: list[str] = []
    size = len(base)
    for _name, line in parsed.columns:
        if current and size + len(line) + 1 > max_chars:
            chunks.append("\n".join([base, *current]))
            current, size = [], len(base)
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join([base, *current]))
    return chunks

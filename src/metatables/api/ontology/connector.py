"""Send the descriptions an author wrote to Auto Ontology's catalog (ADR 0038).

Auto Ontology reads the database itself. MetaTables adds only authored text: after a
table's metadata is committed, its description and its columns' descriptions are set
on the matching catalog nodes. Nothing is stored: a send that fails is repeated by the
next change to that table.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.persistence import table_events
from metatables.api.backend.persistence.models import MetaTable, MetaTableColumn
from metatables.api.ontology.client import Hit, OntologyClient, OntologyUnavailable

logger = logging.getLogger(__name__)


def _same_schema(hit: Hit, schema: str) -> bool:
    return not schema or not hit.schema or hit.schema.lower() == schema.lower()


def send_descriptions(client: OntologyClient, session: Session, table_uid: UUID) -> int:
    """Set one table's authored descriptions; returns how many nodes were set."""
    table = session.get(MetaTable, table_uid)
    if table is None:
        return 0
    columns = {name.lower(): text for name, text in session.execute(
        select(MetaTableColumn.name, MetaTableColumn.description).where(
            MetaTableColumn.meta_table_uid == table_uid)) if text and text.strip()}
    if not (table.description or "").strip() and not columns:
        return 0
    name, schema = table.physical_table_name, table.physical_schema
    nodes = [hit for hit in client.search(name, kinds=("Table", "View"))
             if hit.kind == "table" and hit.name.lower() == name.lower() and _same_schema(hit, schema)]
    if len(nodes) != 1:  # not read by Auto Ontology yet, or not told apart
        return 0
    sent = 0
    if (table.description or "").strip():
        client.describe(nodes[0].node_id, table.description.strip())
        sent += 1
    for column, text in columns.items():
        found = [hit for hit in client.search(column, kinds=("Column",))
                 if hit.kind == "column" and hit.name.lower() == column
                 and hit.table_node_id == nodes[0].node_id]
        if len(found) == 1:
            client.describe(found[0].node_id, text.strip())
            sent += 1
    return sent


class DescriptionConnector:
    """One background thread that sends the descriptions of changed tables."""

    def __init__(self, client: OntologyClient, sessions: Callable[[], Callable[[], Session] | None]):
        self._client, self._sessions = client, sessions
        self._pending: queue.Queue[UUID | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="ontology-connector", daemon=True)

    def start(self) -> None:
        table_events.subscribe(self._changed)
        self._thread.start()

    def stop(self) -> None:
        table_events.unsubscribe(self._changed)
        self._pending.put(None)

    def _changed(self, table_uids: frozenset[UUID]) -> None:
        for uid in table_uids:
            self._pending.put(uid)

    def _run(self) -> None:
        while (uid := self._pending.get()) is not None:
            factory = self._sessions()
            if factory is None:
                continue
            try:
                with factory() as session:
                    send_descriptions(self._client, session, uid)
            except OntologyUnavailable as exc:
                logger.warning("descriptions of table %s were not sent: %s", uid, exc)
            except Exception:
                logger.exception("descriptions of table %s were not sent", uid)

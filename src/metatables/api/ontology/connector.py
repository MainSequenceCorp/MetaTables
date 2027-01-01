"""Send what authors wrote to Auto Ontology in the background (ADR 0038, ADR 0041).

Auto Ontology reads the database itself. MetaTables adds only what is authored: after a
table's metadata is committed, its description and its columns' descriptions are set
on the matching catalog nodes, and after a deployment, the concepts its project names in
code. A description that was not sent is sent by the next change to that table. Concepts
are tried again a few times, then sent by the next deployment.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.persistence import table_events
from metatables.api.backend.persistence.models import MetaTable, MetaTableColumn
from metatables.api.ontology.client import Hit, OntologyClient, OntologyRefused, OntologyUnavailable
from metatables.api.ontology.concepts import send_concepts

logger = logging.getLogger(__name__)

# A large project is finalized in several requests: its concepts wait for the last one.
SETTLE_SECONDS = 10.0
# How long to wait before each new try while Auto Ontology does not answer.
RETRY_SECONDS = (10.0, 60.0, 300.0, 900.0)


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


class OntologyConnector:
    """One background thread: no request and no deployment waits for Auto Ontology."""

    def __init__(self, client: OntologyClient, sessions: Callable[[], Callable[[], Session] | None], *,
                 settle: float = SETTLE_SECONDS, retries: tuple[float, ...] = RETRY_SECONDS):
        self._client, self._sessions = client, sessions
        self._settle, self._retries = settle, retries
        # Table uids, provider keys, and None to stop.
        self._pending: queue.Queue[UUID | str | None] = queue.Queue()
        self._deployments: dict[str, tuple[float, int]] = {}  # provider key -> when, which try
        self._thread = threading.Thread(target=self._run, name="ontology-connector", daemon=True)

    def start(self) -> None:
        table_events.subscribe(self._changed)
        table_events.subscribe_deployments(self._deployed)
        self._thread.start()

    def stop(self) -> None:
        table_events.unsubscribe(self._changed)
        table_events.unsubscribe_deployments(self._deployed)
        self._pending.put(None)

    def _changed(self, table_uids: frozenset[UUID]) -> None:
        for uid in table_uids:
            self._pending.put(uid)

    def _deployed(self, provider_key: str) -> None:
        self._pending.put(provider_key)

    def _run(self) -> None:
        while True:
            due = min(self._deployments.values(), default=None)
            try:
                item = self._pending.get(
                    timeout=None if due is None else max(0.0, due[0] - time.monotonic()))
            except queue.Empty:
                provider = min(self._deployments, key=self._deployments.__getitem__)
                self._send_concepts(provider, self._deployments.pop(provider)[1])
                continue
            if item is None:
                return
            if isinstance(item, str):  # a new deployment replaces a waiting try of an older one
                self._deployments[item] = (time.monotonic() + self._settle, 0)
            else:
                self._send_descriptions(item)

    def _send_descriptions(self, uid: UUID) -> None:
        factory = self._sessions()
        if factory is None:
            return
        try:
            with factory() as session:
                send_descriptions(self._client, session, uid)
        except OntologyUnavailable as exc:
            logger.warning("descriptions of table %s were not sent: %s", uid, exc)
        except Exception:
            logger.exception("descriptions of table %s were not sent", uid)

    def _send_concepts(self, provider: str, tried: int) -> None:
        factory = self._sessions()
        if factory is None:
            return
        try:
            with factory() as session:
                if send_concepts(self._client, session, provider):
                    logger.info("concepts of %s were sent", provider)
        except OntologyRefused as exc:
            hint = (" MetaTables' Auto Ontology account needs the role admin."
                    if exc.status in (401, 403) else "")
            logger.warning("concepts of %s were refused: %s %s%s", provider, exc, exc.detail or "", hint)
        except OntologyUnavailable as exc:
            if tried < len(self._retries):
                wait = self._retries[tried]
                self._deployments[provider] = (time.monotonic() + wait, tried + 1)
                logger.warning("concepts of %s were not sent, next try in %.0f s: %s", provider, wait, exc)
            else:
                logger.warning("concepts of %s were not sent; the next deployment sends them: %s",
                               provider, exc)
        except Exception:
            logger.exception("concepts of %s were not sent", provider)

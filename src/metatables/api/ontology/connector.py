"""Send what authors wrote to Auto Ontology in the background (ADR 0038, ADR 0041).

Auto Ontology reads the database itself. MetaTables adds only what is authored: after a
table's metadata is committed, its description and its columns' descriptions are set
on the matching catalog nodes, and after a deployment, the concepts its project names in
code. Concepts are tried again a few times. What was not sent, because Auto Ontology had not
read the table yet or did not answer, is sent by ``send_all`` once a day.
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
from metatables.api.backend.persistence.models import DataSource, MetaTable, MetaTableColumn
from metatables.api.ontology.client import Hit, OntologyClient, OntologyRefused, OntologyUnavailable
from metatables.api.ontology.concepts import POSTGRESQL, load_project, send_concepts

logger = logging.getLogger(__name__)

# A large project is finalized in several requests: its concepts wait for the last one.
SETTLE_SECONDS = 10.0
# How long to wait before each new try while Auto Ontology does not answer.
RETRY_SECONDS = (10.0, 60.0, 300.0, 900.0)
# The same for the daily Job. Auto Ontology takes one project's concepts at a time and turns
# away the next, which the connector may be sending.
JOB_RETRY_SECONDS = (5.0, 15.0, 30.0, 60.0)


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


def physical_schemas(session: Session) -> list[str]:
    found = set()
    for source in session.scalars(select(DataSource).where(DataSource.class_type.in_(POSTGRESQL))):
        default = source.configuration.get("default_schema") or "public"
        found |= {schema or default for schema in session.scalars(
            select(MetaTable.physical_schema).where(MetaTable.data_source_uid == source.uid).distinct())}
    return sorted(found)


def _providers(session: Session) -> list[str]:
    return list(session.scalars(select(MetaTable.migration_provider_key).distinct()
                                .where(MetaTable.migration_provider_key.is_not(None))
                                .order_by(MetaTable.migration_provider_key)))


def sent_tables(session: Session) -> dict[tuple[str, str], list[tuple[str, str, bool]]]:
    """Every table of the projects that have concepts: their import sends all of them."""
    return {table.key: [(column.name, column.type, column.nullable) for column in table.columns]
            for provider in _providers(session) if (project := load_project(session, provider)) is not None
            for table in project.tables}


def send_all_descriptions(client: OntologyClient, session: Session) -> int:
    """Set the authored descriptions that differ, of every table Auto Ontology has read."""
    authored: dict[str, dict[tuple[str, str], tuple[str, dict[str, str]]]] = {}
    for source in session.scalars(select(DataSource).where(DataSource.class_type.in_(POSTGRESQL))):
        tables = authored.setdefault(source.configuration["database_name"], {})
        columns: dict[UUID, dict[str, str]] = {}
        for uid, name, text in session.execute(
                select(MetaTableColumn.meta_table_uid, MetaTableColumn.name, MetaTableColumn.description)
                .join(MetaTable, MetaTable.uid == MetaTableColumn.meta_table_uid)
                .where(MetaTable.data_source_uid == source.uid)):
            if (text or "").strip():
                columns.setdefault(uid, {})[name] = text.strip()
        default = source.configuration.get("default_schema") or "public"
        for table in session.scalars(select(MetaTable).where(MetaTable.data_source_uid == source.uid)):
            tables[table.physical_schema or default, table.physical_table_name] = (
                (table.description or "").strip(), columns.get(table.uid, {}))
    session.rollback()  # no transaction stays open while Auto Ontology answers
    sent, databases = 0, client.databases()
    for database in authored.keys() & databases.keys():
        for schema, schema_id in client.schemas(databases[database]).items():
            for there in client.tables(schema_id):
                text, columns = authored[database].get((schema, there.name), ("", {}))
                changes = [(there.node_id, text)] if text and text != there.description else []
                if columns:
                    known = client.columns(there.node_id)
                    changes += [(known[name].node_id, wanted) for name, wanted in columns.items()
                                if name in known and wanted != known[name].description]
                for node_id, wanted in changes:
                    client.describe(node_id, wanted)
                sent += len(changes)
    return sent


def _send_concepts_patiently(client: OntologyClient, session: Session, provider: str,
                             retries: tuple[float, ...]) -> bool:
    for wait in retries:
        try:
            return send_concepts(client, session, provider)
        except OntologyRefused:
            raise  # a new try would be refused too
        except OntologyUnavailable as exc:
            logger.warning("concepts of %s were not sent, next try in %.0f s: %s", provider, wait, exc)
            time.sleep(wait)
    return send_concepts(client, session, provider)


def send_all(client: OntologyClient, session: Session, *,
             retries: tuple[float, ...] = JOB_RETRY_SECONDS) -> dict[str, int]:
    """Send everything authors wrote. One project's refusal does not keep back the others'."""
    sent = refused = 0
    for provider in _providers(session):
        try:
            sent += _send_concepts_patiently(client, session, provider, retries)
        except OntologyRefused as exc:
            refused += 1
            logger.warning("concepts of %s were refused: %s %s", provider, exc, exc.detail or "")
    return {"descriptions": send_all_descriptions(client, session), "projects": sent, "refused": refused}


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

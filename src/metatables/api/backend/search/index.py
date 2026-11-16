"""Keep search documents current inside catalog transactions; embed them afterwards.

Every catalog session collects the tables whose metadata a flush touched and
rewrites their documents just before commit, in the same transaction. Vectors are
written later by the API's background worker (``embed_pending``) and are used only
while they embed the current document hash.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Callable, Iterable
from itertools import chain
from uuid import UUID

from sqlalchemy import delete, event, inspect, select
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.models import (
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableLabel,
    MetaTableNamespace,
    MetaTableSearchDocument,
    MetaTableSearchVector,
    Namespace,
    TimeIndexTable,
    utc_now,
)
from metatables.api.backend.search.embeddings import Embedder

_TABLES, _NAMESPACES, _LABELS = "search_tables", "search_namespaces", "search_labels"
EMBED_BATCH = 16
documents_changed = threading.Event()


def mark_search_documents(session: Session, table_uids: Iterable[UUID]) -> None:
    """Mark tables changed by bulk statements, which flush events do not report."""
    session.info.setdefault(_TABLES, set()).update(table_uids)


def refresh_search_documents(session: Session, table_uids: Iterable[UUID]) -> int:
    """Rewrite the documents of existing tables; returns how many changed."""
    from metatables.api.backend.search.documents import build_documents, document_hash
    uids = list(dict.fromkeys(table_uids))
    if not uids:
        return 0
    documents = build_documents(session, uids)
    existing = {row.meta_table_uid: row for row in session.scalars(
        select(MetaTableSearchDocument).where(MetaTableSearchDocument.meta_table_uid.in_(uids)))}
    changed = 0
    for uid in uids:
        document, row = documents.get(uid), existing.get(uid)
        if document is None:
            if row is not None:
                session.delete(row)
            continue
        digest = document_hash(document)
        if row is None:
            session.add(MetaTableSearchDocument(meta_table_uid=uid, document=document, document_hash=digest))
        elif row.document_hash != digest:
            row.document, row.document_hash, row.updated_at = document, digest, utc_now()
        else:
            continue
        changed += 1
    session.flush()
    return changed


def _collect(session: Session, _context) -> None:
    tables = session.info.setdefault(_TABLES, set())
    for item in chain(session.new, session.dirty, session.deleted):
        if isinstance(item, MetaTable):
            tables.add(item.uid)
        elif isinstance(item, (MetaTableColumn, MetaTableLabel, MetaTableNamespace, TimeIndexTable)):
            tables.add(item.meta_table_uid)
        elif isinstance(item, Namespace):
            session.info.setdefault(_NAMESPACES, set()).add(item.uid)
        elif isinstance(item, Label):
            session.info.setdefault(_LABELS, set()).add(item.uid)


_ready_engines: "weakref.WeakSet" = weakref.WeakSet()


def _search_tables_exist(session: Session) -> bool:
    """False only on a catalog older than the search migration, e.g. during an upgrade test."""
    engine = session.get_bind().engine
    if engine not in _ready_engines:
        if not inspect(session.connection()).has_table(MetaTableSearchDocument.__tablename__):
            return False
        _ready_engines.add(engine)
    return True


def _refresh_before_commit(session: Session) -> None:
    tables = session.info.pop(_TABLES, set())
    namespaces = session.info.pop(_NAMESPACES, set())
    labels = session.info.pop(_LABELS, set())
    if not (tables or namespaces or labels) or not _search_tables_exist(session):
        return
    if namespaces:
        tables.update(session.scalars(select(MetaTableNamespace.meta_table_uid).where(
            MetaTableNamespace.namespace_uid.in_(namespaces))))
    if labels:
        tables.update(session.scalars(
            select(MetaTableLabel.meta_table_uid).where(MetaTableLabel.label_uid.in_(labels))))
    tables.discard(None)
    if tables and refresh_search_documents(session, tables):
        session.info["search_documents_changed"] = True


def _after_commit(session: Session) -> None:
    if session.info.pop("search_documents_changed", False):
        documents_changed.set()


def _forget(session: Session, *_args) -> None:
    for key in (_TABLES, _NAMESPACES, _LABELS, "search_documents_changed"):
        session.info.pop(key, None)


event.listen(Session, "after_flush", _collect)
event.listen(Session, "before_commit", _refresh_before_commit)
event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_rollback", _forget)


def repair_missing_documents(factory: Callable[[], Session]) -> int:
    """Build documents for tables that have none, e.g. after a restore."""
    with factory() as session:
        missing = list(session.scalars(select(MetaTable.uid).where(~MetaTable.uid.in_(
            select(MetaTableSearchDocument.meta_table_uid)))))
        if not missing:
            return 0
        from metatables.api.backend.persistence.locking import lock_catalog
        lock_catalog(session)
        changed = refresh_search_documents(session, missing)
        session.commit()
        return changed


def embed_pending(factory: Callable[[], Session], embedder: Embedder, *, batch: int = EMBED_BATCH) -> int:
    """Embed up to ``batch`` stale documents outside any transaction, then store them if unchanged."""
    with factory() as session:
        rows = session.execute(
            select(MetaTableSearchDocument.meta_table_uid, MetaTableSearchDocument.document_hash,
                   MetaTableSearchDocument.document)
            .where(
                (MetaTableSearchDocument.vector_model.is_(None))
                | (MetaTableSearchDocument.vector_model != embedder.model)
                | (MetaTableSearchDocument.vector_document_hash.is_(None))
                | (MetaTableSearchDocument.vector_document_hash != MetaTableSearchDocument.document_hash)
            )
            .order_by(MetaTableSearchDocument.updated_at.desc())
            .limit(batch)
        ).all()
    if not rows:
        return 0
    from metatables.api.backend.search.documents import document_chunks
    chunks = [(uid, digest, document_chunks(document)) for uid, digest, document in rows]
    vectors = embedder.documents([text for _uid, _digest, texts in chunks for text in texts])
    from metatables.api.backend.persistence.locking import lock_catalog
    with factory() as session:
        lock_catalog(session)
        position = 0
        for uid, digest, texts in chunks:
            selected, position = vectors[position:position + len(texts)], position + len(texts)
            current = session.get(MetaTableSearchDocument, uid)
            if current is None or current.document_hash != digest:
                continue
            session.execute(delete(MetaTableSearchVector).where(MetaTableSearchVector.meta_table_uid == uid))
            session.add_all(MetaTableSearchVector(
                meta_table_uid=uid, chunk=index, model=embedder.model, document_hash=digest,
                vector=vector.astype("<f4").tobytes(),
            ) for index, vector in enumerate(selected))
            current.vector_model, current.vector_document_hash = embedder.model, digest
        session.commit()
    return len(rows)

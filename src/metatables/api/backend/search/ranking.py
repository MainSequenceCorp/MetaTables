"""Rank the caller's visible tables by keywords (BM25) and meaning, merged by rank.

Every ranking runs only over tables the grant predicate admitted, including the
keyword statistics, so hidden tables never influence or appear in results.
"""

from __future__ import annotations

import math
import re
import threading
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.models import MetaTableSearchDocument, MetaTableSearchVector
from metatables.api.backend.persistence.table_body_filter import visible_table_uids
from metatables.api.backend.search.documents import field_value, parse_document
from metatables.api.backend.search.embeddings import Embedder, current_embedder
from metatables.api.backend.search.text import terms

K1, B, RRF_K = 1.2, 0.75, 60
TABLE_FIELD_WEIGHT = 2.0
MEANING_CANDIDATES = 100
_LOAD_BATCH = 500
_COLUMN_LOGICAL_NAME = re.compile(r"logical name (?P<logical>[^)]*)\)")


@dataclass(frozen=True)
class IndexedDocument:
    uid: UUID
    document_hash: str
    weights: Mapping[str, float]
    length: float
    columns: tuple[tuple[str, frozenset[str]], ...]


def index_document(uid: UUID, document_hash: str, document: str) -> IndexedDocument:
    parsed = parse_document(document)
    weights: Counter = Counter()
    for line in (*parsed.table_lines, *parsed.namespace_lines):
        for term in terms(field_value(line)):
            weights[term] += TABLE_FIELD_WEIGHT
    columns = []
    for name, line in parsed.columns:
        for term in terms(line):
            weights[term] += 1.0
        # A column matches by what it is called, not by words its description mentions.
        match = _COLUMN_LOGICAL_NAME.search(line.split(": ", 1)[0])
        columns.append((name, frozenset(terms(name + " " + (match["logical"] if match else "")))))
    return IndexedDocument(uid, document_hash, dict(weights), float(sum(weights.values())) or 1.0,
                           tuple(columns))


def keyword_ranking(documents: Sequence[IndexedDocument], query_terms: Iterable[str]) -> list[UUID]:
    unique = set(query_terms)
    if not documents or not unique:
        return []
    count = len(documents)
    average = sum(document.length for document in documents) / count
    frequency = {term: sum(term in document.weights for document in documents) for term in unique}
    idf = {term: math.log(1 + (count - n + 0.5) / (n + 0.5)) for term, n in frequency.items() if n}
    scored = []
    for document in documents:
        score = 0.0
        for term, weight in idf.items():
            tf = document.weights.get(term)
            if tf:
                score += weight * tf * (K1 + 1) / (tf + K1 * (1 - B + B * document.length / average))
        if score > 0:
            scored.append((score, document.uid))
    scored.sort(key=lambda item: (-item[0], str(item[1])))
    return [uid for _score, uid in scored]


def matched_columns(document: IndexedDocument, query_terms: Iterable[str]) -> list[str]:
    wanted = set(query_terms)
    return [name for name, column_terms in document.columns if column_terms & wanted]


def fuse(*rankings: Sequence[UUID]) -> dict[UUID, float]:
    """Reciprocal rank fusion: no score normalization or weights to tune."""
    scores: dict[UUID, float] = defaultdict(float)
    for ranking in rankings:
        for position, uid in enumerate(ranking, 1):
            scores[uid] += 1.0 / (RRF_K + position)
    return scores


@dataclass
class SearchCache:
    """Per-process copy of documents and vectors, refreshed by hash on every search."""

    documents: dict[UUID, IndexedDocument] = field(default_factory=dict)
    vectors: dict[UUID, tuple[str, str, np.ndarray]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    _compiled: tuple[list[UUID], np.ndarray, np.ndarray] | None = None

    def sync(self, session: Session, model: str | None) -> None:
        rows = session.execute(select(
            MetaTableSearchDocument.meta_table_uid, MetaTableSearchDocument.document_hash,
            MetaTableSearchDocument.vector_model, MetaTableSearchDocument.vector_document_hash,
        )).all()
        current = {uid: digest for uid, digest, _model, _vector_hash in rows}
        for uid in set(self.documents) - set(current):
            del self.documents[uid]
        stale = [uid for uid, digest in current.items()
                 if uid not in self.documents or self.documents[uid].document_hash != digest]
        for start in range(0, len(stale), _LOAD_BATCH):
            for uid, digest, document in session.execute(select(
                MetaTableSearchDocument.meta_table_uid, MetaTableSearchDocument.document_hash,
                MetaTableSearchDocument.document,
            ).where(MetaTableSearchDocument.meta_table_uid.in_(stale[start:start + _LOAD_BATCH]))):
                self.documents[uid] = index_document(uid, digest, document)
        ready = {uid: digest for uid, digest, vector_model, vector_hash in rows
                 if model is not None and vector_model == model and vector_hash == digest}
        changed = False
        for uid in set(self.vectors) - set(ready):
            del self.vectors[uid]
            changed = True
        missing = [uid for uid, digest in ready.items() if self.vectors.get(uid, ("", ""))[:2] != (model, digest)]
        for start in range(0, len(missing), _LOAD_BATCH):
            chunks = defaultdict(list)
            for uid, digest, vector in session.execute(select(
                MetaTableSearchVector.meta_table_uid, MetaTableSearchVector.document_hash,
                MetaTableSearchVector.vector,
            ).where(
                MetaTableSearchVector.meta_table_uid.in_(missing[start:start + _LOAD_BATCH]),
                MetaTableSearchVector.model == model,
            ).order_by(MetaTableSearchVector.meta_table_uid, MetaTableSearchVector.chunk)):
                if digest == ready[uid]:
                    chunks[uid].append(np.frombuffer(vector, dtype="<f4"))
            for uid, vectors in chunks.items():
                self.vectors[uid] = (model, ready[uid], np.vstack(vectors))
                changed = True
        if changed:
            self._compiled = None

    def meaning_ranking(self, visible: set[UUID], query: np.ndarray,
                        limit: int = MEANING_CANDIDATES) -> list[UUID]:
        if self._compiled is None:
            owners = list(self.vectors)
            if not owners:
                return []
            matrices = [self.vectors[uid][2] for uid in owners]
            rows = np.concatenate([np.full(len(matrix), index) for index, matrix in enumerate(matrices)])
            self._compiled = (owners, rows, np.vstack(matrices))
        owners, rows, matrix = self._compiled
        if matrix.shape[1] != query.shape[0]:
            return []
        best = np.full(len(owners), -np.inf, dtype=np.float32)
        np.maximum.at(best, rows, matrix @ query.astype(np.float32))
        ranked = sorted(
            ((float(best[index]), uid) for index, uid in enumerate(owners) if uid in visible),
            key=lambda item: (-item[0], str(item[1])),
        )
        return [uid for _score, uid in ranked[:limit]]


_caches: dict[str, SearchCache] = {}
_caches_lock = threading.Lock()


def cache_for(session: Session) -> SearchCache:
    key = session.get_bind().url.render_as_string(hide_password=True)
    with _caches_lock:
        return _caches.setdefault(key, SearchCache())


@dataclass(frozen=True)
class SearchHit:
    table_uid: UUID
    score: float
    matched_columns: list[str]


@dataclass(frozen=True)
class SearchOutcome:
    semantic: bool
    hits: list[SearchHit]


def search_tables(session: Session, *, actor: TrustedActorFacts, q: str,
                  filters: Mapping, limit: int, embedder: Embedder | None = None) -> SearchOutcome:
    visible = set(visible_table_uids(session, actor=actor, filters=filters))
    embedder = embedder or current_embedder()
    query_terms = terms(q)
    cache = cache_for(session)
    with cache.lock:
        cache.sync(session, embedder.model if embedder else None)
        documents = [cache.documents[uid] for uid in visible if uid in cache.documents]
        keyword = keyword_ranking(documents, query_terms)
        meaning = cache.meaning_ranking(visible, embedder.query(q)) if embedder else []
        fused = fuse(keyword, meaning)
        ordered = sorted(fused.items(), key=lambda item: (-item[1], str(item[0])))[:limit]
        hits = [SearchHit(uid, score, matched_columns(cache.documents[uid], query_terms)
                          if uid in cache.documents else []) for uid, score in ordered]
    return SearchOutcome(semantic=embedder is not None, hits=hits)

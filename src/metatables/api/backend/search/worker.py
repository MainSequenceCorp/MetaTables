"""One background thread per API process that keeps search vectors current."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from sqlalchemy.orm import Session

from metatables.api.backend.search.embeddings import embeddings_enabled, load_embedder
from metatables.api.backend.search.index import (
    documents_changed,
    embed_pending,
    repair_missing_documents,
)

logger = logging.getLogger(__name__)

IDLE_SECONDS = 30.0


class SearchIndexWorker:
    """Repairs missing documents, then embeds stale ones; wakes when a commit changes documents."""

    def __init__(self, factory: Callable[[], Callable[[], Session] | None]):
        self._factory = factory
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="metatables-search-index", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        documents_changed.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            busy = False
            try:
                factory = self._factory()
                if factory is not None:
                    repair_missing_documents(factory)
                    embedder = load_embedder() if embeddings_enabled() else None
                    if embedder is not None and not self._stop.is_set():
                        busy = embed_pending(factory, embedder) > 0
            except Exception:
                logger.warning("Search index maintenance failed; retrying", exc_info=True)
            if not busy:
                documents_changed.wait(IDLE_SECONDS)
                documents_changed.clear()

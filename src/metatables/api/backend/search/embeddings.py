"""The pinned local embedding model; search falls back to keywords while it is unavailable."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import numpy as np

logger = logging.getLogger(__name__)

MODEL = "BAAI/bge-small-en-v1.5"
ENABLE_ENVIRONMENT = "METATABLES_SEARCH_EMBEDDINGS"


class Embedder(Protocol):
    model: str

    def documents(self, texts: Sequence[str]) -> np.ndarray: ...

    def query(self, text: str) -> np.ndarray: ...


def normalized(vectors) -> np.ndarray:
    matrix = np.atleast_2d(np.asarray(vectors, dtype=np.float32))
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms == 0, 1, norms)


class FastEmbedder:
    """``fastembed`` ONNX inference; the model downloads into the MetaTables cache once."""

    model = MODEL

    def __init__(self, cache_dir: Path | None = None):
        from fastembed import TextEmbedding
        from platformdirs import user_cache_dir

        directory = cache_dir or Path(user_cache_dir("metatables")) / "embedding-models"
        directory.mkdir(parents=True, exist_ok=True)
        self._model = TextEmbedding(model_name=MODEL, cache_dir=str(directory))

    def documents(self, texts: Sequence[str]) -> np.ndarray:
        return normalized(list(self._model.embed(list(texts), batch_size=16)))

    def query(self, text: str) -> np.ndarray:
        return normalized(list(self._model.query_embed(text)))[0]


_lock = threading.Lock()
_embedder: Embedder | None = None


def embeddings_enabled() -> bool:
    return os.environ.get(ENABLE_ENVIRONMENT, "on").strip().lower() not in {"0", "off", "false", "no"}


def current_embedder() -> Embedder | None:
    return _embedder


def set_embedder(embedder: Embedder | None) -> None:
    global _embedder
    with _lock:
        _embedder = embedder


def load_embedder() -> Embedder | None:
    """Load once per process; a failure leaves search on keywords and is retried later."""
    global _embedder
    if _embedder is not None or not embeddings_enabled():
        return _embedder
    with _lock:
        if _embedder is None:
            try:
                _embedder = FastEmbedder()
            except Exception:
                logger.warning("Search embedding model %s is unavailable; keyword search only", MODEL,
                               exc_info=True)
    return _embedder

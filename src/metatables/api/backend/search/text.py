"""Keyword terms: identifiers split into words, English stems, no stopwords."""

from __future__ import annotations

import re
from functools import lru_cache

from py_rust_stemmers import SnowballStemmer

_TOKEN = re.compile(r"[^\W_]+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_PLURAL_ACRONYM = re.compile(r"[A-Z]{2,}s")
_STEMMER = SnowballStemmer("english")
STOPWORDS = frozenset(
    "a an and are as at be by for from has in is it its of on or that the this to with".split()
)


def words(text: str | None) -> list[str]:
    """Split on punctuation and underscores, then ASCII camelCase: ``closePrice`` -> close, price."""
    result = []
    for token in _TOKEN.findall(text or ""):
        parts = _CAMEL.findall(token) if token.isascii() and not _PLURAL_ACRONYM.fullmatch(token) else ()
        result.extend(part.lower() for part in (parts or (token,)))
    return result


@lru_cache(maxsize=65536)
def stem(word: str) -> str:
    return _STEMMER.stem_word(word)


def terms(text: str | None) -> list[str]:
    return [stem(word) for word in words(text) if word not in STOPWORDS]

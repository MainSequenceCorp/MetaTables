"""Django-compatible label name and ASCII slug normalization without Django."""

from __future__ import annotations

import re
import unicodedata

_WHITESPACE_RE = re.compile(r"\s+")
_DISALLOWED_SLUG_RE = re.compile(r"[^\w\s-]")
_SLUG_SEPARATOR_RE = re.compile(r"[-\s]+")


class LabelInvariantError(ValueError):
    """A label identity or target scope is invalid."""


def normalize_label_name(value: str) -> str:
    if not isinstance(value, str):
        raise LabelInvariantError("Label name must be a string")
    name = _WHITESPACE_RE.sub(" ", value.strip())
    if not 1 <= len(name) <= 100:
        raise LabelInvariantError("Label name must contain 1–100 characters")
    return name


def label_slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = _DISALLOWED_SLUG_RE.sub("", ascii_name.lower())
    slug = _SLUG_SEPARATOR_RE.sub("-", cleaned).strip("-_")
    if not slug or len(slug) > 120:
        raise LabelInvariantError("Label name must produce a slug of 1–120 characters")
    return slug

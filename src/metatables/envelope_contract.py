"""The envelope an application-encrypted value is stored as (ADR 0025).

Shared by the client, which seals and opens envelopes, and the API, which only
recognizes them: ``mt1.<key id>.<base64url(nonce ‖ ciphertext ‖ tag)>``.
"""

from __future__ import annotations

from typing import Any

ENVELOPE_VERSION = "mt1"
SEPARATOR = "."


def column_context(table_name: str, column_name: str) -> str:
    """The associated data that binds an envelope to the column it was written to."""
    return f"{table_name}{SEPARATOR}{column_name}"


def is_envelope(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split(SEPARATOR, 2)
    return len(parts) == 3 and parts[0] == ENVELOPE_VERSION and bool(parts[1]) and bool(parts[2])


def envelope_key_id(value: str) -> str | None:
    return value.split(SEPARATOR, 2)[1] if is_envelope(value) else None


__all__ = ["ENVELOPE_VERSION", "SEPARATOR", "column_context", "envelope_key_id", "is_envelope"]

"""Application-encrypted columns (ADR 0025).

A protected value is encrypted in the application process with a key that is one
Main Sequence Secret per application. The API, the Admin, the Analyst and the
database only ever see the envelope string this module produces; nothing between
the application and the database holds a key.

The Secret's value is a keyring: ``{"active": "<key id>", "keys": {"<key id>":
"<base64, 32 bytes>"}}``. Writes use the active key; reads use the key id the
envelope names, so rotation adds a key and re-encrypts rows without a migration.
"""

from __future__ import annotations

import base64
import json
import os
import secrets as _secrets
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Column as _Column
from sqlalchemy import event as _event
from sqlalchemy.types import Text, TypeDecorator

from metatables.contracts.envelope import (
    ENVELOPE_VERSION,
    SEPARATOR,
    column_context,
    envelope_key_id,
    is_envelope,
)
from metatables.contracts.namespaces import declared_relation, is_default_schema, qualified_name

KEY_BYTES = 32
NONCE_BYTES = 12
_SEPARATOR = SEPARATOR


class EncryptionError(ValueError):
    """A value could not be encrypted or decrypted; never carries plaintext or key material."""

    def __init__(self, message: str, *, code: str, secret: str | None = None):
        super().__init__(message)
        self.code = code
        self.secret = secret


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


@dataclass(frozen=True)
class Keyring:
    """The parsed value of an application's key Secret."""

    active: str
    keys: Mapping[str, bytes]

    @classmethod
    def new(cls, key_id: str | None = None) -> Keyring:
        key_id = key_id or _new_key_id()
        return cls(active=key_id, keys={key_id: _secrets.token_bytes(KEY_BYTES)})

    @classmethod
    def parse(cls, text: str, *, secret: str | None = None) -> Keyring:
        try:
            document = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise EncryptionError(_not_a_keyring(secret), code="invalid_keyring", secret=secret) from exc
        active = document.get("active") if isinstance(document, Mapping) else None
        keys = document.get("keys") if isinstance(document, Mapping) else None
        if not isinstance(active, str) or not active or not isinstance(keys, Mapping) or not keys:
            raise EncryptionError(_not_a_keyring(secret), code="invalid_keyring", secret=secret)
        parsed: dict[str, bytes] = {}
        for key_id, encoded in keys.items():
            try:
                raw = base64.b64decode(str(encoded), validate=True)
            except (TypeError, ValueError) as exc:
                raise EncryptionError(f"Key {key_id!r} of {_label(secret)} is not base64.",
                                      code="invalid_keyring", secret=secret) from exc
            if len(raw) != KEY_BYTES:
                raise EncryptionError(f"Key {key_id!r} of {_label(secret)} must be {KEY_BYTES} bytes.",
                                      code="invalid_keyring", secret=secret)
            parsed[str(key_id)] = raw
        if active not in parsed:
            raise EncryptionError(f"The active key {active!r} of {_label(secret)} is not in its keys.",
                                  code="invalid_keyring", secret=secret)
        return cls(active=active, keys=parsed)

    def render(self) -> str:
        """The Secret value to store; one line, keys in insertion order."""
        return json.dumps({
            "active": self.active,
            "keys": {key_id: base64.b64encode(raw).decode("ascii") for key_id, raw in self.keys.items()},
        })

    def rotated(self, key_id: str | None = None) -> Keyring:
        """The same ring with a fresh active key added; old keys stay for reads."""
        key_id = key_id or _new_key_id(existing=self.keys)
        if key_id in self.keys:
            raise EncryptionError(f"Key id {key_id!r} already exists.", code="duplicate_key_id")
        return Keyring(active=key_id, keys={**self.keys, key_id: _secrets.token_bytes(KEY_BYTES)})

    def without(self, key_id: str) -> Keyring:
        if key_id == self.active:
            raise EncryptionError("The active key cannot be dropped.", code="active_key")
        return Keyring(active=self.active, keys={k: v for k, v in self.keys.items() if k != key_id})


def _label(secret: str | None) -> str:
    return f"the Secret {secret}" if secret else "the keyring"


def _not_a_keyring(secret: str | None) -> str:
    return f"{_label(secret)} does not hold a keyring: expected JSON with 'active' and 'keys'."


def _new_key_id(existing: Mapping[str, Any] | None = None) -> str:
    import datetime

    base = datetime.datetime.now(datetime.UTC).strftime("%Y-%m")
    key_id, n = base, 1
    while existing and key_id in existing:
        n += 1
        key_id = f"{base}-{n}"
    return key_id


def encrypt_value(plaintext: str, *, keyring: Keyring, context: str) -> str:
    """AES-256-GCM under the active key with a fresh nonce; the context is authenticated."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not isinstance(plaintext, str):
        raise EncryptionError("Only text values can be encrypted.", code="not_text")
    if _SEPARATOR in keyring.active:
        raise EncryptionError("A key id cannot contain '.'.", code="invalid_key_id")
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(keyring.keys[keyring.active]).encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
    return _SEPARATOR.join((ENVELOPE_VERSION, keyring.active, _b64url_encode(nonce + sealed)))


def decrypt_value(envelope: str, *, keyring: Keyring, context: str) -> str:
    """Open an envelope in the column it was written to; tampering or a moved value fails."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not is_envelope(envelope):
        raise EncryptionError("The value is not an encrypted envelope.", code="not_envelope")
    _, key_id, payload = envelope.split(_SEPARATOR, 2)
    key = keyring.keys.get(key_id)
    if key is None:
        raise EncryptionError(f"The keyring has no key {key_id!r}; it may have been dropped before re-encryption.",
                              code="unknown_key_id")
    try:
        raw = _b64url_decode(payload)
        plaintext = AESGCM(key).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], context.encode("utf-8"))
    except (InvalidTag, ValueError) as exc:
        raise EncryptionError("The value does not decrypt in this column: it was tampered with or moved.",
                              code="invalid_envelope") from exc
    return plaintext.decode("utf-8")


# --- The column type ----------------------------------------------------------------


class EncryptedString(TypeDecorator):
    """A text column whose values are encrypted in the application process (ADR 0025).

    ``secret`` names the Environment Secret holding the application's keyring. The
    platform mixins bind the type to its table and column when the model's table is
    built, so an envelope decrypts only in the column it was written to.
    """

    impl = Text
    cache_ok = True

    def __init__(self, *, secret: str, context: str | None = None):
        secret = str(secret or "").strip()
        if not secret:
            raise ValueError("EncryptedString requires the name of the Secret holding its keyring.")
        super().__init__()
        self.secret = secret
        self.context = context

    def bind_to(self, table_name: str, column_name: str) -> None:
        self.context = column_context(table_name, column_name)

    def _require_context(self) -> str:
        if not self.context:
            raise EncryptionError(
                "EncryptedString is not bound to a table column; declare it on a "
                "PlatformManagedMetaTable model or pass context=.",
                code="unbound_column", secret=self.secret,
            )
        return self.context

    def process_bind_param(self, value, dialect):
        if value is None or is_envelope(value):
            return value
        return encrypt_value(_as_text(value, self.context or "?"), keyring=keyring_for_secret(self.secret),
                             context=self._require_context())

    def process_result_value(self, value, dialect):
        if value is None or not is_envelope(value):
            return value
        return decrypt_value(value, keyring=keyring_for_secret(self.secret), context=self._require_context())

    def __repr__(self) -> str:
        return f"EncryptedString(secret={self.secret!r})"


def _bind_on_attach(column, table):
    """Bind the type to its column whenever SQLAlchemy attaches the column to a table.

    This does not depend on the platform mixins' table hook, so models built by
    other mixins (ms-markets) or plain ``Table`` objects are bound too.
    """
    if isinstance(getattr(column, "type", None), EncryptedString) and getattr(table, "name", None):
        # Like ``bound_name``: two namespaces may each have ``account.token`` (ADR 0042).
        column.type.bind_to(
            qualified_name(getattr(table, "schema", None), str(table.name)), str(column.name))


_event.listen(_Column, "after_parent_attach", _bind_on_attach)


# --- Keyring resolution -------------------------------------------------------------

KeyringSource = Callable[[str], str]
_lock = threading.Lock()
_cache: dict[str, Keyring] = {}
_source: KeyringSource | None = None


def _platform_secret_value(name: str) -> str:
    """Read the application's key Secret by name as the current SDK identity."""
    from mainsequence.client import Secret
    from mainsequence.client.utils import DoesNotExist

    try:
        secret = Secret.get(name=name, timeout=30)
    except DoesNotExist as exc:
        raise EncryptionError(
            f"The Secret {name} does not exist in this Environment. Create it with "
            f"`metatables encryption new-keyring` and grant it to this workload.",
            code="secret_missing", secret=name,
        ) from exc
    except Exception as exc:  # permission, connectivity: the SDK's own errors
        raise EncryptionError(
            f"The Secret {name} cannot be read by this identity: {type(exc).__name__}. "
            "Grant it `value_reader` in the workflow file.",
            code="secret_unavailable", secret=name,
        ) from exc
    value = secret.value.get_secret_value() if secret.value is not None else ""
    if not value:
        raise EncryptionError(f"The Secret {name} is empty.", code="invalid_keyring", secret=name)
    return value


def set_keyring_source(source: KeyringSource | None) -> None:
    """Replace how Secret values are read (tests, offline tools); clears the cache."""
    global _source
    with _lock:
        _source = source
        _cache.clear()


def forget_keyrings() -> None:
    with _lock:
        _cache.clear()


def keyring_for_secret(name: str) -> Keyring:
    """The keyring of ``name``, read once per process and kept in memory only."""
    name = str(name or "").strip()
    if not name:
        raise EncryptionError("An encrypted column must name its Secret.", code="secret_missing")
    with _lock:
        cached = _cache.get(name)
    if cached is not None:
        return cached
    source = _source or _platform_secret_value
    keyring = Keyring.parse(source(name), secret=name)
    with _lock:
        _cache[name] = keyring
    return keyring


# --- Helpers over rows and frames ---------------------------------------------------


def encrypted_columns(table: Any) -> dict[str, str]:
    """``{column name: secret name}`` for a MetaTable (model or dict) with encrypted columns."""
    columns = table.get("columns") if isinstance(table, Mapping) else getattr(table, "columns", None)
    result: dict[str, str] = {}
    for column in columns or ():
        encryption = column.get("encryption") if isinstance(column, Mapping) else getattr(column, "encryption", None)
        if isinstance(encryption, Mapping):
            secret = encryption.get("secret")
        else:
            secret = getattr(encryption, "secret", None)
        name = column.get("name") if isinstance(column, Mapping) else getattr(column, "name", None)
        if secret and name:
            result[str(name)] = str(secret)
    return result


def bound_name(table: Any) -> str:
    """The table's part of what an envelope is bound to: ``ledger.account`` on every engine (ADR 0042)."""
    def read(source: Any, name: str) -> Any:
        return source.get(name) if isinstance(source, Mapping) else getattr(source, name, None)

    name, schema, namespace = (
        read(table, field) for field in ("physical_table_name", "physical_schema", "namespace"))
    if name:
        engine = read(read(table, "data_source"), "class_type")
        if engine is None and namespace and is_default_schema(schema):
            # Only SQLite stores a namespace in the name; a wrong guess makes values unreadable.
            raise EncryptionError(f"The engine of table {name} is unknown; it is needed to bind envelopes.",
                                  code="physical_name_unknown")
        return qualified_name(*declared_relation(
            schema, str(name), namespace=namespace, sqlite=engine == "sqlite"))
    raise EncryptionError("The table's physical name is unknown; it is needed to bind envelopes.",
                          code="physical_name_unknown")


def encrypt_frame(frame: Any, *, table: Any) -> Any:
    """Encrypt the protected columns of a DataFrame before upload; fails closed."""
    columns = encrypted_columns(table)
    present = [name for name in columns if name in frame.columns]
    if not present:
        return frame
    bound = bound_name(table)
    frame = frame.copy()
    for name in present:
        keyring = keyring_for_secret(columns[name])
        context = column_context(bound, name)
        frame[name] = [
            None if value is None or (isinstance(value, float) and value != value)
            else value if is_envelope(value)
            else encrypt_value(_as_text(value, name), keyring=keyring, context=context)
            for value in frame[name].tolist()
        ]
    return frame


def _as_text(value: Any, column: str) -> str:
    if isinstance(value, str):
        return value
    raise EncryptionError(f"Column {column!r} is encrypted and accepts text only; got {type(value).__name__}.",
                          code="not_text")


def decrypt_frame(frame: Any, *, table: Any) -> Any:
    """Decrypt the protected columns a process may read; others stay envelopes.

    ``frame.attrs["undecrypted_columns"]`` lists the columns left as envelopes
    because their Secret could not be read.
    """
    columns = encrypted_columns(table)
    present = [name for name in columns if name in frame.columns]
    if not present:
        return frame
    bound = bound_name(table)
    undecrypted: list[str] = []
    for name in present:
        try:
            keyring = keyring_for_secret(columns[name])
        except EncryptionError:
            undecrypted.append(name)
            continue
        context = column_context(bound, name)
        frame[name] = [
            decrypt_value(value, keyring=keyring, context=context) if is_envelope(value) else value
            for value in frame[name].tolist()
        ]
    frame.attrs["undecrypted_columns"] = undecrypted
    return frame


def decrypt_rows(rows: list[dict[str, Any]], *, table: Any) -> list[str]:
    """Decrypt protected columns of row dicts in place; returns the columns left as envelopes."""
    columns = encrypted_columns(table)
    if not columns or not rows:
        return []
    bound = bound_name(table)
    undecrypted: list[str] = []
    for name, secret in columns.items():
        if not any(name in row for row in rows):
            continue
        try:
            keyring = keyring_for_secret(secret)
        except EncryptionError:
            undecrypted.append(name)
            continue
        context = column_context(bound, name)
        for row in rows:
            value = row.get(name)
            if is_envelope(value):
                row[name] = decrypt_value(value, keyring=keyring, context=context)
    return undecrypted


def decrypt_values(values: Iterable[Any], *, secret: str, table: str, column: str) -> list[Any]:
    """Decrypt one column of a raw SQL result by hand; non-envelopes pass through."""
    keyring = keyring_for_secret(secret)
    context = column_context(table, column)
    return [decrypt_value(value, keyring=keyring, context=context) if is_envelope(value) else value
            for value in values]


__all__ = [
    "ENVELOPE_VERSION",
    "EncryptedString",
    "EncryptionError",
    "Keyring",
    "column_context",
    "decrypt_frame",
    "decrypt_rows",
    "decrypt_value",
    "decrypt_values",
    "encrypt_frame",
    "encrypt_value",
    "encrypted_columns",
    "envelope_key_id",
    "forget_keyrings",
    "is_envelope",
    "keyring_for_secret",
    "set_keyring_source",
]

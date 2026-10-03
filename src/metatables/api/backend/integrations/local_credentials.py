"""AES-GCM local CredentialStore using the caller's catalog transaction."""

import base64
import json
import logging
import secrets
from contextlib import nullcontext
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from metatables.api.backend.integrations.credential_store import (
    REFERENCE_PURPOSES,
    CredentialStoreError,
    validate_value,
)
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import Credential, CredentialVault, DataSource

logger = logging.getLogger(__name__)


def _encode(value):
    return base64.b64encode(value).decode("ascii")


def _decode(value):
    return base64.b64decode(value, validate=True)


def _aad(catalog_uid, uid, purpose, key_id, version):
    return json.dumps([str(catalog_uid), str(uid), purpose, key_id, version], separators=(",", ":")).encode("utf-8")


class LocalCredentialStore:
    def __init__(self, keys, factory, *, session=None, creator=None):
        self.keys, self.factory, self.session, self.creator = keys, factory, session, creator

    def bind(self, session, creator=None):
        return LocalCredentialStore(self.keys, self.factory, session=session, creator=creator)

    def context(self):
        if self.session is not None:
            return nullcontext(self.session)
        try:
            return self.factory()()
        except (TypeError, AttributeError) as exc:
            raise CredentialStoreError("credential_catalog_uninitialized") from exc

    def transaction(self):
        if self.session is None:
            raise CredentialStoreError("credential_transaction_required")
        lock_catalog(self.session)
        return self.session

    def vault(self, session):
        try:
            vault = session.get(CredentialVault, 1)
        except SQLAlchemyError as exc:
            raise CredentialStoreError("credential_catalog_uninitialized") from exc
        if vault is None:
            raise CredentialStoreError("credential_catalog_uninitialized")
        return vault

    def checked_key(self, vault, key_id):
        key = self.keys.load(vault.catalog_uid, key_id)
        check = vault.key_checks.get(key_id)
        if check is None:
            raise CredentialStoreError("credential_key_invalid")
        try:
            plain = AESGCM(key).decrypt(_decode(check["nonce"]), _decode(check["value"]),
                _aad(vault.catalog_uid, vault.catalog_uid, "key_check", key_id, 1))
            if plain != b"MetaTables credential key v1":
                raise ValueError()
        except (InvalidTag, ValueError, KeyError, TypeError) as exc:
            raise CredentialStoreError("credential_key_invalid") from exc
        return key

    def initialize(self, key_id="primary"):
        """Explicit admin initialization only. Never replace a missing existing key."""
        session = self.transaction()
        vault = self.vault(session)
        if vault.active_key_id is not None:
            self.checked_key(vault, vault.active_key_id)
            return
        if session.scalar(select(Credential.uid).limit(1)) or vault.key_checks:
            raise CredentialStoreError("credential_key_invalid")
        self.add_key(vault, key_id)
        vault.active_key_id = key_id
        session.flush()

    def add_key(self, vault, key_id):
        key = self.keys.provision(vault.catalog_uid, key_id)
        nonce = secrets.token_bytes(12)
        value = AESGCM(key).encrypt(nonce, b"MetaTables credential key v1",
            _aad(vault.catalog_uid, vault.catalog_uid, "key_check", key_id, 1))
        vault.key_checks = vault.key_checks | {key_id: dict(nonce=_encode(nonce), value=_encode(value))}
        return key

    def encrypt(self, vault, row, value, key):
        row.nonce = _encode(secrets.token_bytes(12))
        row.ciphertext = _encode(AESGCM(key).encrypt(_decode(row.nonce), value.encode("utf-8"),
            _aad(vault.catalog_uid, row.uid, row.purpose, row.key_id, row.format_version)))

    def create(self, value, purpose):
        validate_value(value, purpose)
        return self.import_value(uuid4(), value, purpose)

    def import_value(self, uid, value, purpose):
        """Explicit migration preserves UUID; no automatic SDK fallback on resolve."""
        validate_value(value, purpose)
        session = self.transaction()
        vault = self.vault(session)
        if vault.active_key_id is None:
            raise CredentialStoreError("credential_catalog_uninitialized")
        existing = session.get(Credential, uid)
        if existing:
            if self.resolve(uid, purpose) != value:
                raise CredentialStoreError("credential_authentication_failed")
            return uid
        if self.creator is None:
            raise CredentialStoreError("credential_transaction_required")
        key = self.checked_key(vault, vault.active_key_id)
        row = Credential(uid=uid, purpose=purpose, key_id=vault.active_key_id,
            format_version=1, created_by_user_uid=self.creator)
        self.encrypt(vault, row, value, key)
        session.add(row)
        session.flush()
        return uid

    def plaintext(self, vault, row, purpose):
        if row.purpose != purpose:
            raise CredentialStoreError("credential_purpose_mismatch")
        if row.format_version != 1:
            raise CredentialStoreError("credential_authentication_failed")
        key = self.checked_key(vault, row.key_id)
        try:
            return AESGCM(key).decrypt(_decode(row.nonce), _decode(row.ciphertext),
                _aad(vault.catalog_uid, row.uid, row.purpose, row.key_id, row.format_version)).decode("utf-8")
        except (InvalidTag, ValueError, TypeError, UnicodeError) as exc:
            raise CredentialStoreError("credential_authentication_failed") from exc

    def resolve(self, uid, purpose):
        with self.context() as session:
            vault = self.vault(session)
            row = session.get(Credential, UUID(str(uid)))
            if row is None:
                raise CredentialStoreError("credential_not_found")
            return self.plaintext(vault, row, purpose)

    def delete(self, uid):
        session = self.transaction()
        uid = UUID(str(uid))
        for source in session.scalars(select(DataSource)):
            if any(str(source.configuration.get(field)) == str(uid) for field in REFERENCE_PURPOSES):
                raise CredentialStoreError("credential_in_use")
        row = session.get(Credential, uid)
        if row is not None:
            session.delete(row)
            session.flush()

    def rotate(self, key_id, *, batch_size=100):
        """One resumable batch, under catalog lock. Caller commits every batch."""
        session = self.transaction()
        vault = self.vault(session)
        if not vault.active_key_id:
            raise CredentialStoreError("credential_catalog_uninitialized")
        self.checked_key(vault, vault.active_key_id)
        key = self.checked_key(vault, key_id) if key_id in vault.key_checks else self.add_key(vault, key_id)
        vault.active_key_id = key_id
        rows = list(session.scalars(select(Credential).where(Credential.key_id != key_id).order_by(Credential.uid).limit(batch_size)))
        for row in rows:
            value = self.plaintext(vault, row, row.purpose)
            row.key_id = key_id
            self.encrypt(vault, row, value, key)
        session.flush()
        return len(rows)

    def descriptor(self):
        try:
            with self.context() as session:
                vault = self.vault(session)
                if not vault.active_key_id:
                    raise CredentialStoreError("credential_catalog_uninitialized")
                key_ids = set(session.scalars(select(Credential.key_id).distinct())) | {vault.active_key_id}
                for key_id in key_ids:
                    self.checked_key(vault, key_id)
            return dict(provider="local_encrypted", status="ready", error=None)
        except CredentialStoreError as exc:
            return dict(provider="local_encrypted", status="uninitialized" if exc.code == "credential_catalog_uninitialized" else "unavailable", error=exc.message)
        except SQLAlchemyError:
            logger.warning("Local credential catalog cannot be read", exc_info=True)
            return dict(provider="local_encrypted", status="unavailable", error="The local credential catalog cannot be read.")

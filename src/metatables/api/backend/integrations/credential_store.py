"""Credential persistence contract; providers own storage, never authorization."""

from typing import Literal, Protocol
from uuid import UUID, uuid4

from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

CredentialPurpose = Literal["database_password", "tls_ca", "tls_certificate", "tls_key"]
REFERENCE_PURPOSES = {
    "password_secret_uid": "database_password",
    "tls_ca_secret_uid": "tls_ca",
    "tls_certificate_secret_uid": "tls_certificate",
    "tls_key_secret_uid": "tls_key",
}
MAX_CREDENTIAL_BYTES = 1_048_576


class CredentialStoreError(DataSourceIntegrationError):
    """Safe diagnostics: provider exceptions and values never leave this boundary."""

    MESSAGES = {
        "credential_catalog_uninitialized": "Initialize the local catalog in Settings before saving credentials.",
        "credential_key_unavailable": "The local credential key is missing or locked. Restore its keyring entry or protected key file; do not generate a replacement.",
        "credential_key_provider_unavailable": "No supported native keyring is available. Configure local_credentials.provider: file and a protected key_directory for headless use.",
        "credential_key_file_unprotected": "Local credential key files must be owned by the API account with private permissions.",
        "credential_key_invalid": "The local credential key is malformed or does not match this catalog. Restore the original key.",
        "credential_not_found": "The credential reference is unavailable. Enter a replacement or explicitly import its existing SDK Secret.",
        "credential_authentication_failed": "The encrypted credential failed authentication. Restore its original key and catalog backup.",
        "credential_purpose_mismatch": "The credential reference cannot be used for this purpose.",
        "credential_in_use": "The credential is still referenced by a DataSource.",
        "credential_value_invalid": "The credential is empty, too large or has an unsupported purpose.",
        "credential_sdk_unavailable": "SDK Secret access failed. Verify the hosted execution context and Secret permissions.",
        "credential_transaction_required": "Credential changes require a catalog transaction.",
    }

    def __init__(self, code):
        super().__init__(code)
        self.message = self.MESSAGES.get(code, "Credential storage is unavailable.")


class CredentialStore(Protocol):
    def create(self, value: str, purpose: CredentialPurpose) -> UUID: ...
    def resolve(self, uid: UUID, purpose: CredentialPurpose) -> str: ...
    def delete(self, uid: UUID) -> None: ...
    def descriptor(self) -> dict: ...


def validate_value(value, purpose):
    if purpose not in REFERENCE_PURPOSES.values() or not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_CREDENTIAL_BYTES:
        raise CredentialStoreError("credential_value_invalid")


class UnavailableCredentialStore:
    """An explicit unconfigured dependency, never an implicit SDK fallback."""

    def create(self, value, purpose):
        raise CredentialStoreError("credential_catalog_uninitialized")

    def resolve(self, uid, purpose):
        raise CredentialStoreError("credential_catalog_uninitialized")

    def delete(self, uid):
        raise CredentialStoreError("credential_catalog_uninitialized")

    def descriptor(self):
        return dict(provider="unconfigured", status="uninitialized", error=CredentialStoreError("credential_catalog_uninitialized").message)


class SDKCredentialStore:
    """Hosted protection is the existing SDK Secret service; no local encryption."""

    def create(self, value, purpose):
        validate_value(value, purpose)
        from mainsequence.client import Secret
        try:
            name = f"METATABLES_{purpose.upper()}_{uuid4().hex}"
            secret = Secret.create(name=name, value=value, timeout=15)
            if secret.uid is None:
                secret = Secret.get(name=name, timeout=15)
            return UUID(str(secret.uid))
        except Exception as exc:
            raise CredentialStoreError("credential_sdk_unavailable") from exc

    def resolve(self, uid, purpose):
        from mainsequence.client import Secret
        try:
            secret = Secret.get_by_uid(str(uid), timeout=15)
            if secret.value is None:
                raise ValueError("Empty Secret")
            value = secret.value.get_secret_value()
            validate_value(value, purpose)
            return value
        except Exception as exc:
            raise CredentialStoreError("credential_sdk_unavailable") from exc

    def delete(self, uid):
        from mainsequence.client import Secret
        try:
            Secret.destroy_by_uid(str(uid), timeout=15)
        except Exception as exc:
            raise CredentialStoreError("credential_sdk_unavailable") from exc

    def descriptor(self):
        # Readiness is delegated to SDK admission, not a probe for every page load.
        return dict(provider="sdk_secrets", status="managed", error=None)


def bind_store(store, session, creator=None):
    """Bind local SQL writes to the service transaction; SDK stays independent."""
    binder = getattr(store, "bind", None)
    return binder(session, creator) if binder is not None else store


def resolve_optional(store, uid, purpose):
    return None if uid is None else store.resolve(UUID(str(uid)), purpose)

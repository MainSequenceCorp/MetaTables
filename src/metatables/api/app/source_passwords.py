"""Persist write-only credential fields through the runtime's CredentialStore."""

import logging
from contextlib import contextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from pydantic import SecretStr

from metatables.api.backend.integrations.credential_store import (
    REFERENCE_PURPOSES,
    CredentialStoreError,
)

logger = logging.getLogger(__name__)


@dataclass
class PasswordConfiguration:
    values: dict
    saved: bool = False

    def mark_saved(self):
        self.saved = True


@contextmanager
def password_configuration(configuration: dict, password: SecretStr | None, credentials, *, tls=None):
    prepared = PasswordConfiguration(dict(configuration))
    created = []
    fields = {"password_secret_uid": password} | (tls or {})
    try:
        for field, value in fields.items():
            if value is not None:
                uid = credentials.create(value.get_secret_value(), REFERENCE_PURPOSES[field])
                created.append(uid)
                prepared.values[field] = str(uid)
        yield prepared
    except CredentialStoreError as exc:
        raise HTTPException(503, exc.message) from exc
    finally:
        if not prepared.saved:
            for uid in reversed(created):
                try:
                    credentials.delete(uid)
                except Exception:
                    # Local rows roll back with the session. Hosted cleanup
                    # compensates only newly created Secrets, never old refs.
                    logger.exception("Failed to delete a newly created credential during rollback")

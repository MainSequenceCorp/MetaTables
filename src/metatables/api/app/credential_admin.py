"""Explicit local credential lifecycle commands; no listener or plaintext output."""

from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.app.configuration import DeploymentConfiguration
from metatables.api.app.runtime import resolve_sdk_user_identity
from metatables.api.backend.integrations.catalog_data_sources import resolve_source
from metatables.api.backend.integrations.credential_keys import key_provider
from metatables.api.backend.integrations.credential_store import (
    REFERENCE_PURPOSES,
    CredentialStoreError,
    SDKCredentialStore,
)
from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
from metatables.api.backend.integrations.source_validation import validate_connection
from metatables.api.backend.persistence.database import create_catalog_engine
from metatables.api.backend.persistence.models import DataSource


@contextmanager
def local_store(database: Path, configuration: Path):
    deployment = DeploymentConfiguration.load(configuration)
    deployment.require_development()
    identity = resolve_sdk_user_identity()
    if not identity.actor_facts or not identity.actor_facts[1]:
        raise RuntimeError("Credential administration requires platform admin access.")
    if not database.is_absolute() or not database.is_file():
        raise RuntimeError("Choose the existing local catalog's absolute database path.")
    from metatables.api.backend.backends.registry import engine_descriptor
    from metatables.api.backend.operations.catalog_schema import validate_system_schema
    keys = key_provider(deployment.local_credentials, configuration.resolve().parent)
    engine = create_catalog_engine(f"sqlite:///{database}", allow_sqlite=True)
    try:
        with engine.connect() as connection:
            validate_system_schema(connection, engine_descriptor("sqlite").catalog)
        factory = sessionmaker(engine, expire_on_commit=False)
        yield LocalCredentialStore(keys, lambda: factory), factory, identity.user_uid
    finally:
        engine.dispose()


def initialize(database, configuration):
    with local_store(database, configuration) as (store, factory, user):
        with factory() as session:
            store.bind(session, user).initialize()
            session.commit()


def rotate(database, configuration, key_id, *, batch_size=100):
    if not 1 <= batch_size <= 1000:
        raise RuntimeError("Rotation batch size must be between 1 and 1000.")
    total = 0
    with local_store(database, configuration) as (store, factory, user):
        while True:
            with factory() as session:
                count = store.bind(session, user).rotate(key_id, batch_size=batch_size)
                session.commit()
            total += count
            if count < batch_size:
                return total


def import_references(store, session, user, sdk=None):
    """Import one transaction, validate affected sources; preserve SDK records."""
    credentials = store.bind(session, user)
    credentials.transaction()
    credentials.initialize()
    sdk = sdk or SDKCredentialStore()
    imported = set()
    for row in session.scalars(select(DataSource)):
        if row.class_type == "sqlite":
            continue
        for field, purpose in REFERENCE_PURPOSES.items():
            reference = row.configuration.get(field)
            if reference:
                uid = UUID(reference)
                try:
                    credentials.resolve(uid, purpose)
                except CredentialStoreError as exc:
                    if exc.code != "credential_not_found":
                        raise
                    credentials.import_value(uid, sdk.resolve(uid, purpose), purpose)
                    imported.add(uid)
        if row.storage_access_mode != "disabled":
            validate_connection(resolve_source(row, credentials, binding=RuntimeStorageBinding()))
    return len(imported)


def import_sdk(database, configuration):
    with local_store(database, configuration) as (store, factory, user):
        with factory() as session:
            count = import_references(store, session, user)
            session.commit()
            return count


def remove_unused(database, configuration, uid):
    with local_store(database, configuration) as (store, factory, user):
        with factory() as session:
            store.bind(session, user).delete(uid)
            session.commit()

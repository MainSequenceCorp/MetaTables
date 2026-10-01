"""Run private credential persistence against each existing real-engine fixture."""

from uuid import uuid4

from sqlalchemy import inspect, select
from sqlalchemy.orm import sessionmaker

from metatables.api.backend.integrations.credential_keys import FileKeyProvider
from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
from metatables.api.backend.persistence.database import upgrade_catalog
from metatables.api.backend.persistence.models import Credential


def test_encrypted_credential_migration_roundtrip_and_rollback(engine, tmp_path):
    upgrade_catalog(engine)
    assert {"credential", "credential_vault"} <= set(inspect(engine).get_table_names())
    factory = sessionmaker(engine, expire_on_commit=False)
    store = LocalCredentialStore(FileKeyProvider(tmp_path / "keys"), lambda: factory)
    user = uuid4()
    large_pem = "-----BEGIN CERTIFICATE-----\n" + "a" * 100_000 + "\n-----END CERTIFICATE-----\n"
    with factory() as session:
        bound = store.bind(session, user)
        bound.initialize()
        uid = bound.create(large_pem, "tls_ca")
        session.commit()
    assert store.resolve(uid, "tls_ca") == large_pem
    with factory() as session:
        bound = store.bind(session, user)
        discarded = bound.create("rollback-password", "database_password")
        session.rollback()
    with factory() as session:
        assert session.get(Credential, discarded) is None
        assert list(session.scalars(select(Credential.uid))) == [uid]

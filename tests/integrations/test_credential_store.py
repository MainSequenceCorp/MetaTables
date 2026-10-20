"""Real SQL transactions, AES authentication, recovery and local key files."""

import base64
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.backend.integrations.credential_keys import FileKeyProvider, NativeKeyProvider
from metatables.api.backend.integrations.credential_store import (
    CredentialStoreError,
    SDKCredentialStore,
)
from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import Credential, CredentialVault, DataSource


@pytest.fixture
def vault(tmp_path):
    database = tmp_path / "catalog.sqlite"
    engine = create_catalog_engine(f"sqlite:///{database}", allow_sqlite=True)
    upgrade_catalog(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    keys = FileKeyProvider(tmp_path / "keys")
    store = LocalCredentialStore(keys, lambda: factory)
    user = uuid4()
    with factory() as session:
        store.bind(session, user).initialize()
        catalog_uid = session.get(CredentialVault, 1).catalog_uid
        session.commit()
    yield SimpleNamespace(database=database, engine=engine, factory=factory, keys=keys,
        store=store, user=user, catalog_uid=catalog_uid)
    engine.dispose()


def save(vault, value="  private-password  ", purpose="database_password"):
    with vault.factory() as session:
        uid = vault.store.bind(session, vault.user).create(value, purpose)
        session.commit()
    return uid


def test_roundtrip_restarts_in_a_fresh_python_process_without_sdk(vault):
    uid = save(vault)
    assert vault.store.resolve(uid, "database_password") == "  private-password  "
    code = '''
import sys
from sqlalchemy.orm import sessionmaker
from metatables.api.backend.persistence.database import create_catalog_engine
from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
from metatables.api.backend.integrations.credential_keys import FileKeyProvider
from uuid import UUID
engine=create_catalog_engine("sqlite:///"+sys.argv[1],allow_sqlite=True)
factory=sessionmaker(engine)
store=LocalCredentialStore(FileKeyProvider(sys.argv[2]),lambda:factory)
assert store.resolve(UUID(sys.argv[3]),"database_password")=="  private-password  "
engine.dispose()
print("Recovered")
'''
    result = subprocess.run([sys.executable, "-c", code, str(vault.database), str(vault.keys.directory), str(uid)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Recovered"
    assert b"private-password" not in vault.database.read_bytes()
    with vault.factory() as session:
        record = session.get(Credential, uid)
        assert record.created_by_user_uid == vault.user and record.format_version == 1


def test_credential_and_source_rollback_are_one_transaction(vault):
    with vault.factory() as session:
        uid = vault.store.bind(session, vault.user).create("secret", "database_password")
        session.add(DataSource(created_by_user_uid=vault.user, display_name="draft", class_type="postgresql",
            configuration={"password_secret_uid": str(uid)}))
        session.flush()
        session.rollback()
    with vault.factory() as session:
        assert session.get(Credential, uid) is None
        assert session.scalar(select(DataSource.uid)) is None


@pytest.mark.parametrize("purpose", ["database_password", "tls_ca", "tls_certificate", "tls_key"])
def test_credential_purpose_and_fresh_nonce(vault, purpose):
    one, two = save(vault, "same value", purpose), save(vault, "same value", purpose)
    with vault.factory() as session:
        assert session.get(Credential, one).nonce != session.get(Credential, two).nonce
        assert session.get(Credential, one).ciphertext != session.get(Credential, two).ciphertext
    assert vault.store.resolve(one, purpose) == "same value"
    other = "tls_key" if purpose != "tls_key" else "database_password"
    with pytest.raises(CredentialStoreError, match="purpose_mismatch"):
        vault.store.resolve(one, other)


@pytest.mark.parametrize("field", ["uid", "nonce", "ciphertext", "purpose", "format_version"])
def test_tampering_fails_authentication(vault, field):
    uid = save(vault)
    lookup, purpose = uid, "database_password"
    with vault.factory() as session:
        row = session.get(Credential, uid)
        if field == "uid":
            row.uid = lookup = uuid4()
        elif field == "purpose":
            row.purpose = purpose = "tls_ca"
        elif field == "format_version":
            row.format_version = 2
        else:
            setattr(row, field, base64.b64encode(b"tampered value").decode())
        session.commit()
    with pytest.raises(CredentialStoreError, match="authentication_failed"):
        vault.store.resolve(lookup, purpose)


def test_missing_and_wrong_keys_are_not_replaced(vault):
    uid = save(vault)
    path = vault.keys.path(vault.catalog_uid, "primary")
    original = path.read_bytes()
    path.unlink()
    with pytest.raises(CredentialStoreError, match="key_unavailable"):
        vault.store.resolve(uid, "database_password")
    with vault.factory() as session, pytest.raises(CredentialStoreError, match="key_unavailable"):
        vault.store.bind(session, vault.user).initialize()
    assert not path.exists()
    path.write_bytes(base64.b64encode(b"x" * 32)); path.chmod(0o600)
    with pytest.raises(CredentialStoreError, match="key_invalid"):
        vault.store.resolve(uid, "database_password")
    assert path.read_bytes() == base64.b64encode(b"x" * 32)
    path.write_bytes(original)
    assert vault.store.resolve(uid, "database_password") == "  private-password  "


def test_file_provider_rejects_public_files_and_symlinks(vault):
    path = vault.keys.path(vault.catalog_uid, "primary")
    if sys.platform != "win32":
        path.chmod(0o644)
        with pytest.raises(CredentialStoreError, match="unprotected"):
            vault.keys.load(vault.catalog_uid, "primary")
        path.chmod(0o600)
    target = path.with_suffix(".backup")
    path.rename(target); path.symlink_to(target)
    with pytest.raises(CredentialStoreError, match="unprotected"):
        vault.keys.load(vault.catalog_uid, "primary")


def test_rotation_is_resumable_and_preserves_references(vault):
    uids = [save(vault, f"secret-{i}") for i in range(3)]
    with vault.factory() as session:
        assert vault.store.bind(session, vault.user).rotate("next", batch_size=1) == 1
        session.commit()
    assert all(vault.store.resolve(uid, "database_password") == f"secret-{i}" for i, uid in enumerate(uids))
    with vault.factory() as session:
        assert vault.store.bind(session, vault.user).rotate("next", batch_size=10) == 2
        session.commit()
    with vault.factory() as session:
        assert set(session.scalars(select(Credential.key_id))) == {"next"}
    assert vault.keys.path(vault.catalog_uid, "primary").exists()


def test_deletion_checks_all_reference_fields(vault):
    uid = save(vault, "certificate", "tls_ca")
    with vault.factory() as session:
        source = DataSource(created_by_user_uid=vault.user, display_name="shared", class_type="postgresql", configuration={"tls_ca_secret_uid": str(uid)})
        session.add(source); session.commit()
        bound = vault.store.bind(session, vault.user)
        with pytest.raises(CredentialStoreError, match="in_use"):
            bound.delete(uid)
        session.delete(source); session.flush()
        bound.delete(uid); session.commit()
    with pytest.raises(CredentialStoreError, match="not_found"):
        vault.store.resolve(uid, "tls_ca")


def test_hosted_does_not_invoke_local_crypto_or_keys(monkeypatch):
    from mainsequence.client import Secret
    calls, uid = [], uuid4()
    monkeypatch.setattr(NativeKeyProvider, "provision", lambda *a: pytest.fail("Hosted provisioned local key"))
    monkeypatch.setattr(LocalCredentialStore, "encrypt", lambda *a: pytest.fail("Hosted encrypted locally"))
    monkeypatch.setattr(Secret, "create", lambda **kw: (calls.append(kw) or SimpleNamespace(uid=str(uid))))
    from pydantic import SecretStr
    monkeypatch.setattr(Secret, "get_by_uid", lambda *a, **kw: SimpleNamespace(value=SecretStr("hosted secret")))
    monkeypatch.setattr(Secret, "destroy_by_uid", lambda *a, **kw: calls.append("delete"))
    store = SDKCredentialStore()
    assert store.create("hosted secret", "database_password") == uid
    assert store.resolve(uid, "database_password") == "hosted secret"
    store.delete(uid)
    assert len(calls) == 2 and calls[0]["value"] == "hosted secret"


def test_explicit_sdk_import_preserves_uuid_and_is_restartable(vault, monkeypatch):
    from metatables.api.app.credential_admin import import_references
    uid, calls = uuid4(), []
    with vault.factory() as session:
        session.add(DataSource(created_by_user_uid=vault.user, display_name="old reference", class_type="postgresql",
            configuration=dict(host="db.test", database_name="db", database_user="reader", password_secret_uid=str(uid))))
        session.commit()
    sdk = SimpleNamespace(resolve=lambda reference, purpose: (calls.append((reference, purpose)) or "imported password"))
    verified = []
    monkeypatch.setattr("metatables.api.app.credential_admin.validate_connection", lambda source: verified.append(source.connection.password))
    with vault.factory() as session:
        assert import_references(vault.store, session, vault.user, sdk) == 1
        session.commit()
    assert calls == [(uid, "database_password")]
    assert vault.store.resolve(uid, "database_password") == "imported password"
    with vault.factory() as session:
        assert import_references(vault.store, session, vault.user, sdk) == 0
        session.commit()
    assert len(calls) == 1 and verified == ["imported password", "imported password"]


def test_failed_import_validation_rolls_back_new_credentials(vault, monkeypatch):
    from metatables.api.app.credential_admin import import_references
    uid = uuid4()
    with vault.factory() as session:
        session.add(DataSource(created_by_user_uid=vault.user, display_name="old reference", class_type="postgresql",
            configuration=dict(host="db.test", database_name="db", database_user="reader", password_secret_uid=str(uid))))
        session.commit()
    def fail(source):
        raise RuntimeError("Database validation failed")
    monkeypatch.setattr("metatables.api.app.credential_admin.validate_connection", fail)
    with pytest.raises(RuntimeError), vault.factory() as session:
        import_references(vault.store, session, vault.user, SimpleNamespace(resolve=lambda *a: "import password"))
    with vault.factory() as session:
        assert session.get(Credential, uid) is None
        assert session.scalar(select(DataSource)).configuration["password_secret_uid"] == str(uid)


def test_credential_cli_opens_the_local_store_without_platform_admin(vault, tmp_path, monkeypatch):
    from metatables.api.app.credential_admin import local_store
    uid = save(vault)
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: keys\n")
    monkeypatch.setattr("metatables.api.app.credential_admin.resolve_sdk_user_identity",
                        lambda: SimpleNamespace(user_uid=vault.user, actor_facts=(frozenset(), False)))
    with local_store(vault.database, configuration) as (store, factory, user):
        assert user == vault.user
        assert store.resolve(uid, "database_password") == "  private-password  "

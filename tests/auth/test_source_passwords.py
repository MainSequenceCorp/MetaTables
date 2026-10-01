"""Platform Secret creation without storing submitted credential values."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

from metatables.api.app.source_passwords import password_configuration
from metatables.api.backend.integrations.credential_store import SDKCredentialStore


def test_secret_create_can_resolve_uid_when_the_platform_returns_only_a_name(monkeypatch):
    from mainsequence.client import Secret
    uid, created = uuid4(), []
    monkeypatch.setattr(Secret, "create", lambda **kwargs: (created.append(kwargs) or SimpleNamespace(uid=None)))
    def lookup(*, name, timeout):
        assert name == created[0]["name"]
        return SimpleNamespace(uid=str(uid))
    monkeypatch.setattr(Secret, "get", lookup)
    with password_configuration({"host": "db.test"}, SecretStr("password"), SDKCredentialStore()) as prepared:
        assert prepared.values == {"host": "db.test", "password_secret_uid": str(uid)}
        prepared.mark_saved()


def test_failed_registration_cleans_up_its_new_secret_only(monkeypatch):
    from mainsequence.client import Secret
    uid, deleted = uuid4(), []
    monkeypatch.setattr(Secret, "create", lambda **kwargs: SimpleNamespace(uid=str(uid), delete=lambda **kw: deleted.append(uid)))
    monkeypatch.setattr(Secret, "destroy_by_uid", lambda uid, **kw: deleted.append(__import__("uuid").UUID(uid)))
    previous = {"password_secret_uid": str(uuid4())}
    with pytest.raises(RuntimeError):
        with password_configuration(previous, SecretStr("replacement"), SDKCredentialStore()) as prepared:
            assert prepared.values["password_secret_uid"] == str(uid)
            raise RuntimeError("Registration failed")
    assert deleted == [uid]
    assert previous["password_secret_uid"] != str(uid)

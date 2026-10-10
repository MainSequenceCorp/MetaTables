"""The hosted runtime database comes from configuration.yaml and its Environment Secret (#13)."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from metatables.api.app import runtime_database
from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION, DeploymentConfiguration
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.app.runtime_database import RuntimeDatabaseError, declared_database
from metatables.api.backend.integrations.credential_store import CredentialStoreError


@pytest.fixture
def declare(tmp_path, monkeypatch):
    secrets = {}

    def read_secret(name):
        if name not in secrets:
            raise RuntimeDatabaseError("unavailable", f"Cannot read the Environment Secret {name}.")
        return secrets[name]

    monkeypatch.setattr(runtime_database, "read_secret", read_secret)

    def write(section, uri=None, **files):
        path = tmp_path / "configuration.yaml"
        path.write_text("local_mode_available: false\n" + section)
        if uri is not None:
            secrets["METATABLES_RUNTIME_DATABASE"] = (uuid4(), uri)
        for name in files:
            secrets[name] = (uuid4(), files[name])
        return RuntimeConfig(local_mode=False, configuration_path=path), secrets
    return write


POSTGRESQL = "runtime_database:\n  engine: timescale_db\n  uri_secret: METATABLES_RUNTIME_DATABASE\n"
BASE = SimpleNamespace(resolve=lambda uid, purpose: f"base:{purpose}", create=lambda value, purpose: "created",
                       delete=lambda uid: None, descriptor=lambda: {"provider": "sdk_secrets"})


def test_uri_supplies_the_connection_and_configuration_the_rest(declare):
    config, secrets = declare(POSTGRESQL + "  default_schema: tables\n  tls:\n    mode: verify-full\n"
                              "    ca_secret: DATABASE_CA\n",
                              uri="postgres://metatables:p%40ss%3Aword@db.example.invalid/development",
                              DATABASE_CA="-----BEGIN CERTIFICATE-----")
    declared, candidate, credentials = declared_database(config, BASE)
    uri_uid = secrets["METATABLES_RUNTIME_DATABASE"][0]
    assert declared.uri_secret == "METATABLES_RUNTIME_DATABASE"
    assert candidate["class_type"] == "timescale_db" and candidate["display_name"] == "development"
    assert {key: candidate["configuration"][key] for key in (
        "host", "port", "database_name", "database_user", "default_schema", "ssl_mode",
        "password_secret_uid", "tls_ca_secret_uid")} == {
        "host": "db.example.invalid", "port": 5432, "database_name": "development",
        "database_user": "metatables", "default_schema": "tables", "ssl_mode": "verify-full",
        "password_secret_uid": str(uri_uid), "tls_ca_secret_uid": str(secrets["DATABASE_CA"][0])}
    assert "p@ss" not in repr(candidate)
    # The URI Secret supplies only the login password; other references use the base store.
    assert credentials.resolve(uri_uid, "database_password") == "p@ss:word"
    assert credentials.resolve(secrets["DATABASE_CA"][0], "tls_ca") == "base:tls_ca"
    with pytest.raises(CredentialStoreError, match="purpose_mismatch"):
        credentials.resolve(uri_uid, "tls_key")
    with pytest.raises(CredentialStoreError, match="in_use"):
        credentials.delete(uri_uid)


@pytest.mark.parametrize(("engine", "uri", "expected"), [
    ("mysql", "mysql://metatables:pw@mysql.example.invalid/tables", {"port": 3306, "default_schema": "tables", "ssl_mode": "require"}),
    ("mssql", "mssql://metatables:pw@sql.example.invalid:1444/tables", {"port": 1444, "encrypt": True, "trust_server_certificate": True}),
])
def test_engines_take_their_own_defaults(declare, engine, uri, expected):
    config, _ = declare(f"runtime_database:\n  engine: {engine}\n  uri_secret: METATABLES_RUNTIME_DATABASE\n", uri=uri)
    configuration = declared_database(config, BASE)[1]["configuration"]
    assert {key: configuration[key] for key in expected} == expected


@pytest.mark.parametrize("uri", ["mysql://app:hunter2@db/tables", "postgresql://app@db/tables",
                                 "postgresql://app:hunter2@db/tables?sslmode=disable", "not a uri hunter2"])
def test_invalid_uri_is_explained_without_its_value(declare, uri):
    config, _ = declare(POSTGRESQL, uri=uri)
    with pytest.raises(RuntimeDatabaseError) as raised:
        declared_database(config, BASE)
    assert raised.value.status == "incompatible" and "METATABLES_RUNTIME_DATABASE" in str(raised.value)
    assert "hunter2" not in str(raised.value)


def test_every_environment_logs_in_as_the_shared_runtime_login(declare):
    config, _ = declare(POSTGRESQL, uri="postgresql://metatables_dev:hunter2@db/production")
    with pytest.raises(RuntimeDatabaseError, match="must log in as metatables") as raised:
        declared_database(config, BASE)
    assert raised.value.status == "incompatible" and "hunter2" not in str(raised.value)


def test_missing_declaration_and_missing_secret_name_the_fix(declare):
    config, _ = declare("")
    with pytest.raises(RuntimeDatabaseError, match="declares no runtime database") as raised:
        declared_database(config, BASE)
    assert raised.value.status == "unconfigured"
    config, _ = declare(POSTGRESQL)
    with pytest.raises(RuntimeDatabaseError, match="METATABLES_RUNTIME_DATABASE") as raised:
        declared_database(config, BASE)
    assert raised.value.status == "unavailable"


@pytest.mark.parametrize("section", [
    "runtime_database:\n  engine: mssql\n  uri_secret: URI\n  tls:\n    ca_secret: CA\n",
    "runtime_database:\n  engine: postgresql\n  uri_secret: URI\n  tls:\n    client_certificate_secret: CERT\n",
    "runtime_database:\n  engine: postgresql\n  uri_secret: URI\n  password: inline\n",
    "runtime_database:\n  engine: sqlite\n  uri_secret: URI\n",
])
def test_declaration_is_strict(tmp_path, section):
    path = tmp_path / "configuration.yaml"
    path.write_text(section)
    with pytest.raises(RuntimeError, match="Invalid deployment configuration"):
        DeploymentConfiguration.load(path)


def test_developer_launcher_uses_the_deployment_declaration(tmp_path, monkeypatch):
    capability = tmp_path / "configuration.yaml"
    capability.write_text("local_mode_available: true\n")
    deployed = tmp_path / "deployed.yaml"
    deployed.write_text(POSTGRESQL)
    monkeypatch.setattr(runtime_database, "DEPLOYMENT_CONFIGURATION", deployed)
    config = RuntimeConfig(local_mode=False, developer_mode=True, configuration_path=capability)
    assert runtime_database.declaration(config).engine == "timescale_db"


def test_packaged_deployment_declares_its_runtime_database():
    declared = DeploymentConfiguration.load(DEPLOYMENT_CONFIGURATION).runtime_database
    assert declared.uri_secret == "METATABLES_RUNTIME_DATABASE" and declared.tls.mode == "require"


def test_secret_timeout_fails_hosted_startup_instead_of_serving_a_broken_runtime(tmp_path, monkeypatch):
    from mainsequence.client import Secret
    from mainsequence.client.exceptions import TransportError

    from metatables.api.app.runtime import initialize_runtime

    path = tmp_path / "configuration.yaml"
    path.write_text(POSTGRESQL)

    def timed_out(cls, **kwargs):
        raise TransportError("private upstream details")

    monkeypatch.setattr(Secret, "get", classmethod(timed_out))
    with pytest.raises(RuntimeError, match="Check platform connectivity") as raised:
        initialize_runtime(RuntimeConfig(local_mode=False, configuration_path=path))
    assert "Create it" not in str(raised.value)
    assert "private upstream details" not in str(raised.value)

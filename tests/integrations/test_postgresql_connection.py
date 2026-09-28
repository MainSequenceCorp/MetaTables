from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceAdmissionError
from api.backend.integrations.postgresql_connection import (
    PhysicalConnectionUnavailable,
    open_postgresql_connection,
)
from api.backend.integrations.runtime_data_sources import parse_runtime_data_source


def _source(*, access_mode="read_write"):
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    payload = {
        "data_source_uid": str(source_uid),
        "organization_uid": str(organization_uid),
        "organization_environment_uid": str(environment_uid),
        "class_type": "postgresql",
        "status": "AVAILABLE",
        "storage_access_mode": access_mode,
        "capabilities": {name: True for name in CAPABILITIES},
        "connection": {
            "host": "db.example.test",
            "port": 5432,
            "database_name": "analytics",
            "database_user": "runtime_user",
            "password": "secret-password",
            "ssl_mode": "verify-full",
            "default_schema": "public",
            "default_charset": None,
            "connection_timezone": None,
            "tls_ca_certificate": "secret-ca",
            "tls_client_certificate": "secret-cert",
            "tls_client_key": "secret-key",
        },
    }
    return parse_runtime_data_source(
        payload,
        expected_uid=source_uid,
        expected_organization_uid=organization_uid,
        expected_environment_uid=environment_uid,
    )


def test_postgresql_connection_uses_private_tls_files_and_removes_them(monkeypatch):
    source = _source()
    observed = {}

    class FakeConnection:
        closed = False

        def close(self):
            self.closed = True

    connection = FakeConnection()
    monkeypatch.setattr("psycopg2.extras.register_uuid", lambda **kwargs: None)

    def fake_connect(**kwargs):
        observed.update(kwargs)
        for key, expected in (
            ("sslrootcert", "secret-ca"),
            ("sslcert", "secret-cert"),
            ("sslkey", "secret-key"),
        ):
            path = Path(kwargs[key])
            assert path.read_text() == expected
            assert os.stat(path).st_mode & 0o077 == 0
        return connection

    monkeypatch.setattr(
        "api.backend.integrations.postgresql_connection.psycopg2.connect", fake_connect
    )
    with open_postgresql_connection(
        source, access="write", operation="test_ddl", resolve_host=lambda _: "resolved.host"
    ) as opened:
        assert opened is connection
        assert not connection.closed
    assert connection.closed
    assert observed["host"] == "resolved.host"
    assert observed["password"] == "secret-password"
    assert observed["sslmode"] == "verify-full"
    for key in ("sslrootcert", "sslcert", "sslkey"):
        assert not Path(observed[key]).exists()


def test_failed_connect_cleans_up_tls_files_and_hides_driver_error(monkeypatch):
    source = _source()
    paths = []

    def fail_connect(**kwargs):
        paths.extend(kwargs[key] for key in ("sslrootcert", "sslcert", "sslkey"))
        raise RuntimeError("secret-password in driver error")

    monkeypatch.setattr(
        "api.backend.integrations.postgresql_connection.psycopg2.connect", fail_connect
    )
    with pytest.raises(PhysicalConnectionUnavailable) as captured:
        with open_postgresql_connection(source, access="read", operation="test_read"):
            pass
    assert "secret-password" not in str(captured.value)
    assert all(not Path(path).exists() for path in paths)


def test_read_only_source_cannot_open_write_connection(monkeypatch):
    source = _source(access_mode="read_only")
    monkeypatch.setattr(
        "api.backend.integrations.postgresql_connection.psycopg2.connect",
        lambda **_: pytest.fail("connect should not run"),
    )
    with pytest.raises(DataSourceAdmissionError) as captured:
        with open_postgresql_connection(source, access="write", operation="test_write"):
            pass
    assert captured.value.code == "data_source_write_blocked"

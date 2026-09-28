"""Local physical source fixtures cannot target remote or foreign resources."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from api.backend.domain.data_source_rules import CAPABILITIES
from api.backend.integrations.data_source_provider import LocalDataSourceClient
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


def source_payload(uid, organization_uid, environment_uid, *, host="127.0.0.1"):
    return {
        "data_source_uid": str(uid),
        "organization_uid": str(organization_uid),
        "organization_environment_uid": str(environment_uid),
        "class_type": "postgresql",
        "status": "AVAILABLE",
        "storage_access_mode": "read_write",
        "capabilities": {name: True for name in CAPABILITIES},
        "connection": {
            "host": host,
            "port": 5432,
            "database_name": "local",
            "database_user": "local",
            "password": "local-secret",
            "ssl_mode": "disable",
            "default_schema": "public",
            "default_charset": None,
            "connection_timezone": None,
            "tls_ca_certificate": None,
            "tls_client_certificate": None,
            "tls_client_key": None,
        },
    }


def test_local_provider_validates_scope_and_never_falls_back(tmp_path):
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({"data_sources": [source_payload(source_uid, organization_uid, environment_uid)]}))
    provider = LocalDataSourceClient.from_file(str(path))
    assert provider.get(
        source_uid, organization_uid=organization_uid, environment_uid=environment_uid
    ).connection.host == "127.0.0.1"
    with pytest.raises(DataSourceIntegrationError, match="scope_mismatch"):
        provider.get(source_uid, organization_uid=uuid4(), environment_uid=environment_uid)
    with pytest.raises(DataSourceIntegrationError, match="data_source_not_available"):
        LocalDataSourceClient.from_file(None).get(
            source_uid, organization_uid=organization_uid, environment_uid=environment_uid
        )


@pytest.mark.parametrize("host", ["db.example.test", "10.0.0.1", "0.0.0.0"])
def test_local_provider_rejects_remote_hosts(tmp_path, host):
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({"data_sources": [source_payload(uuid4(), uuid4(), uuid4(), host=host)]}))
    with pytest.raises(RuntimeError, match="non-local"):
        LocalDataSourceClient.from_file(str(path))

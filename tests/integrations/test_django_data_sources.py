from __future__ import annotations

from uuid import uuid4

import httpx
import pytest

from api.backend.domain.data_source_rules import CAPABILITIES
from api.backend.integrations.django_data_sources import (
    DataSourceIntegrationError,
    DjangoDataSourceClient,
    parse_runtime_data_source,
)


def _payload(source_uid, organization_uid, environment_uid):
    return {
        "data_source_uid": str(source_uid),
        "organization_uid": str(organization_uid),
        "organization_environment_uid": str(environment_uid),
        "class_type": "postgresql",
        "status": "AVAILABLE",
        "storage_access_mode": "read_write",
        "capabilities": {name: name != "supports_hypertables" for name in CAPABILITIES},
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


def _client(handler):
    return DjangoDataSourceClient(
        backend_url="https://django.example.test",
        credential_id="bootstrap-id",
        credential_secret="bootstrap-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
    )


def test_fetches_current_granted_snapshot_with_tls_and_caches_only_token():
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/runtime-credentials/token/"):
            assert request.method == "POST"
            return httpx.Response(
                200, json={"access": "runtime-jwt", "token_type": "Bearer", "expires_in": 3600}
            )
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer runtime-jwt"
        if sum(r.method == "GET" for r in requests) == 2:
            return httpx.Response(404, json={"detail": "unavailable"})
        return httpx.Response(200, json=_payload(source_uid, organization_uid, environment_uid))

    client = _client(handler)
    source = client.get(
        source_uid, organization_uid=organization_uid, environment_uid=environment_uid
    )
    assert source.connection.tls_client_key == "secret-key"
    assert source.capabilities.require_capability("supports_table_ddl") is None
    assert "supports_hypertables" not in source.capabilities.enabled_capabilities
    assert "secret-key" not in repr(source)
    assert "secret-password" not in repr(source.connection)
    with pytest.raises(DataSourceIntegrationError, match="data_source_not_available"):
        client.get(source_uid, organization_uid=organization_uid, environment_uid=environment_uid)
    assert [request.method for request in requests] == ["POST", "GET", "GET"]


def test_reexchanges_once_after_a_rejected_access_token():
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    exchanged = 0

    def handler(request):
        nonlocal exchanged
        if request.method == "POST":
            exchanged += 1
            return httpx.Response(
                200, json={"access": f"jwt-{exchanged}", "token_type": "Bearer", "expires_in": 3600}
            )
        if request.headers["Authorization"] == "Bearer jwt-1":
            return httpx.Response(401)
        return httpx.Response(200, json=_payload(source_uid, organization_uid, environment_uid))

    client = _client(handler)
    assert (
        client.get(
            source_uid, organization_uid=organization_uid, environment_uid=environment_uid
        ).uid
        == source_uid
    )
    assert exchanged == 2


@pytest.mark.parametrize(
    "field", ["data_source_uid", "organization_uid", "organization_environment_uid"]
)
def test_rejects_mismatched_uid_scope(field):
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    payload = _payload(source_uid, organization_uid, environment_uid)
    payload[field] = str(uuid4())
    with pytest.raises(DataSourceIntegrationError, match="django_data_source_scope_mismatch"):
        parse_runtime_data_source(
            payload,
            expected_uid=source_uid,
            expected_organization_uid=organization_uid,
            expected_environment_uid=environment_uid,
        )


def test_rejects_malformed_capability_and_connection_without_secret_leak():
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    payload = _payload(source_uid, organization_uid, environment_uid)
    payload["capabilities"]["supports_table_ddl"] = "true"
    with pytest.raises(DataSourceIntegrationError) as captured:
        parse_runtime_data_source(
            payload,
            expected_uid=source_uid,
            expected_organization_uid=organization_uid,
            expected_environment_uid=environment_uid,
        )
    assert captured.value.code == "invalid_django_data_source_response"
    assert "secret-password" not in str(captured.value)


def test_django_outage_and_denied_exchange_are_distinct():
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()

    def unavailable(_request):
        raise httpx.ConnectError("offline")

    with pytest.raises(DataSourceIntegrationError) as captured:
        _client(unavailable).get(
            source_uid, organization_uid=organization_uid, environment_uid=environment_uid
        )
    assert captured.value.code == "django_unavailable"

    def denied(_request):
        return httpx.Response(401, json={"detail": "never expose this"})

    with pytest.raises(DataSourceIntegrationError) as captured:
        _client(denied).get(
            source_uid, organization_uid=organization_uid, environment_uid=environment_uid
        )
    assert captured.value.code == "runtime_credential_rejected"
    assert "never expose this" not in str(captured.value)

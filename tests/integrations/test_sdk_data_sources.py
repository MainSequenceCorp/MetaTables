"""SDK delegation and MetaTables storage capability admission."""

from uuid import uuid4

import pytest
from mainsequence.client import DataSource
from mainsequence.client.models_data_sources import DataSourceRuntimeError
from mainsequence.client.models_data_sources import RuntimeDataSource as SDKRuntimeDataSource

from api.backend.domain.data_source_rules import CAPABILITIES
from api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
    parse_runtime_data_source,
)
from api.backend.integrations.sdk_data_sources import SDKDataSourceProvider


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


def test_fetches_current_sdk_material_for_each_operation(monkeypatch):
    uid, organization, environment = uuid4(), uuid4(), uuid4()
    calls = []
    payload = _payload(uid, organization, environment)

    def lookup(cls, requested, **scope):
        calls.append((requested, scope))
        if len(calls) > 1:
            raise DataSourceRuntimeError("data_source_not_available")
        return SDKRuntimeDataSource.model_validate(payload)

    monkeypatch.setattr(DataSource, "get_runtime_connection", classmethod(lookup))
    provider = SDKDataSourceProvider()
    source = provider.get(uid, organization_uid=organization, environment_uid=environment)
    assert calls == [(uid, {"expected_organization_uid": organization, "expected_environment_uid": environment})]
    assert source.connection.tls_client_key == "secret-key"
    assert "secret-key" not in repr(source)
    assert "secret-password" not in repr(source.connection)
    source.capabilities.require_capability("supports_table_ddl")
    with pytest.raises(DataSourceIntegrationError, match="data_source_not_available"):
        provider.get(uid, organization_uid=organization, environment_uid=environment)
    assert len(calls) == 2


@pytest.mark.parametrize("code", ["runtime_credential_rejected", "data_source_runtime_access_denied", "data_source_unavailable", "data_source_scope_mismatch"])
def test_sdk_failures_preserve_safe_codes(monkeypatch, code):
    def fail(*args, **kwargs):
        raise DataSourceRuntimeError(code)
    monkeypatch.setattr(DataSource, "get_runtime_connection", fail)
    with pytest.raises(DataSourceIntegrationError) as error:
        SDKDataSourceProvider().get(uuid4(), organization_uid=uuid4(), environment_uid=uuid4())
    assert str(error.value) == code


def test_required_domain_capabilities_fail_closed_and_new_sdk_flags_are_ignored(monkeypatch):
    uid, organization, environment = uuid4(), uuid4(), uuid4()
    payload = _payload(uid, organization, environment)
    payload["capabilities"]["future_feature"] = True
    monkeypatch.setattr(DataSource, "get_runtime_connection", lambda *a, **kw: SDKRuntimeDataSource.model_validate(payload))
    provider = SDKDataSourceProvider()
    source = provider.get(uid, organization_uid=organization, environment_uid=environment)
    assert "future_feature" not in source.capabilities.enabled_capabilities
    payload["capabilities"].pop("supports_table_ddl")
    with pytest.raises(DataSourceIntegrationError, match="invalid_data_source_capabilities"):
        provider.get(uid, organization_uid=organization, environment_uid=environment)


def test_metadata_lookup_never_fetches_or_exposes_credentials(monkeypatch):
    uid, organization, environment = uuid4(), uuid4(), uuid4()
    source = DataSource(uid=str(uid), organization_uid=str(organization),
        organization_environment_uid=str(environment), display_name="Analytics", status="AVAILABLE")
    monkeypatch.setattr(DataSource, "get_by_uid", lambda value: source)
    monkeypatch.setattr(DataSource, "get_runtime_connection", lambda *a, **kw: pytest.fail("Credentials requested"))
    result = SDKDataSourceProvider().metadata(uid, organization_uid=organization, environment_uid=environment)
    assert result.display_name == "Analytics"
    assert not hasattr(result, "connection") and not hasattr(result, "extra_arguments")
    assert SDKDataSourceProvider().metadata(uid, organization_uid=uuid4(), environment_uid=environment) is None


@pytest.mark.parametrize("field", ["data_source_uid", "organization_uid", "organization_environment_uid"])
def test_local_source_parser_rejects_mismatched_scope(field):
    uid, organization, environment = uuid4(), uuid4(), uuid4()
    payload = _payload(uid, organization, environment)
    payload[field] = str(uuid4())
    with pytest.raises(DataSourceIntegrationError, match="data_source_scope_mismatch"):
        parse_runtime_data_source(payload, expected_uid=uid, expected_organization_uid=organization, expected_environment_uid=environment)

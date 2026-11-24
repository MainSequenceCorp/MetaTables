"""Public MetaTable client through the mounted ASGI service contract route."""

from __future__ import annotations

import socket
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.usefixtures("stub_source_metadata", "stub_git_source")
import requests
import uvicorn
from fastapi.testclient import TestClient

from metatables import MetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.main import app

ACTOR_UID = "42a688b0-52a1-4c2c-9a35-2f2ff6ba34a6"
RELEASE_UID = "df687829-9cb7-4ca9-ae56-cf11caf5d566"
ENVIRONMENT_UID = "10cb3f65-912f-4597-9ee8-abacb681e106"


@pytest.fixture
def asgi_client():
    # The bypass is local to this test fixture. The signed-proof tests do not use it.
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=UUID(ACTOR_UID),
    )
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(admit_request, None)


def _contract():
    return {
        "version": "relational-table.v1",
        "physical": {"schema": "analytics", "table_name": "orders"},
        "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
    }


def test_public_client_validates_contract_through_asgi(monkeypatch, asgi_client):
    from metatables.models import base

    requests = []

    def in_process_request(*, s, loaders, r_type, url, payload, time_out):
        requests.append((r_type, url, payload))
        assert s is sentinel_session
        assert r_type == "POST"
        assert urlsplit(url).netloc == "127.0.0.1:18500"
        return asgi_client.request(
            r_type,
            urlsplit(url).path,
            json=payload.get("json"),
            params=payload.get("params"),
        )

    sentinel_session = object()
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: sentinel_session))
    monkeypatch.setattr(base, "make_request", in_process_request)

    result = MetaTable.validate_contract(
        table_contract=_contract(), management_mode="external_registered"
    )
    assert result["ok"] is True
    assert result["contract_version"] == "relational-table.v1"
    assert result["normalized_contract"]["physical"] == {
        "relation_kind": "table",
        "schema": "analytics",
        "table_name": "orders",
    }
    assert len(requests) == 1
    assert requests[0][1].endswith("/meta-tables/validate-contract/")


def test_public_client_uses_real_http_transport_to_fastapi(monkeypatch):
    # Bind the socket before starting Uvicorn so the selected port cannot be
    # taken by another process between discovery and startup.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=UUID(ACTOR_UID),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, access_log=False, lifespan="off")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "test HTTP server did not start"

        # The production SDK request function and requests.Session remain in
        # use. Only authentication and the target URL are test-scoped.
        with requests.Session() as session:
            monkeypatch.setenv("METATABLES_API_URL", f"http://127.0.0.1:{port}")
            assert MetaTable.ROOT_URL is None
            monkeypatch.setattr(MetaTable, "LOADERS", None)
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: session))
            result = MetaTable.validate_contract(
                table_contract=_contract(), management_mode="external_registered"
            )
        assert result["ok"] is True
        assert result["normalized_contract"]["physical"]["table_name"] == "orders"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        app.dependency_overrides.pop(admit_request, None)
        assert not thread.is_alive(), "test HTTP server did not stop"


def test_contract_route_reports_validation_error_with_test_actor(asgi_client):
    contract = _contract()
    contract["columns"].append({"name": "uid", "data_type": "uuid"})
    response = asgi_client.post(
        "/meta-tables/validate-contract",
        json={"table_contract": contract, "management_mode": "external_registered"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "duplicate_column"


def test_auth_override_is_scoped_to_fixture():
    assert admit_request not in app.dependency_overrides
    response = TestClient(app).post(
        "/meta-tables/validate-contract",
        json={"table_contract": _contract(), "management_mode": "external_registered"},
    )
    assert response.status_code in (401, 503)


def test_update_constants_route_preserves_public_state_codes(asgi_client):
    response = asgi_client.get("/time-index-table-update-constants")
    assert response.status_code == 200
    payload = response.json()
    assert {
        key: payload[key]
        for key in (
            "UPDATE_SUCCESS_STATE",
            "UPDATE_ERROR_STATE",
            "UPDATE_QUEUED_STATE",
            "UPDATE_UPDATING_STATE",
            "UPDATE_QUEUED_LOADED_STATE",
            "UPDATE_STALE_STATE",
            "UPDATE_INACTIVE",
        )
    } == {
        "UPDATE_SUCCESS_STATE": "S",
        "UPDATE_ERROR_STATE": "E",
        "UPDATE_QUEUED_STATE": "Q",
        "UPDATE_UPDATING_STATE": "U",
        "UPDATE_QUEUED_LOADED_STATE": "Q_L",
        "UPDATE_STALE_STATE": "ST",
        "UPDATE_INACTIVE": "I",
    }
    assert payload["DATA_SOURCE_TYPE_POSTGRESQL_COMPATIBLE"] == [
        "postgresql",
        "timescale_db",
    ]

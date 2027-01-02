"""Exercise the real local request boundary without FastAPI dependency overrides."""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = pytest.mark.usefixtures("stub_source_metadata", "stub_git_source")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.app import runtime
from metatables.api.app.auth import local_actor
from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base

TOKEN = "t" * 48
BASE_URL = "http://127.0.0.1:18473"
REAL_VALIDATE_LISTENER = runtime.validate_local_listener


@pytest.fixture(autouse=True)
def fake_listener_for_asgi_transport(monkeypatch, tmp_path):
    # TestClient has no bound TCP listener; the live smoke test covers the FD path.
    monkeypatch.setattr(runtime, "validate_local_listener", lambda config: None)
    monkeypatch.setenv("METATABLES_LOCAL_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("METATABLES_CATALOG_DATABASE_URL", raising=False)
    monkeypatch.delenv("METATABLES_DATA_SOURCE_UID", raising=False)
    from metatables.api.backend.integrations import credential_keys
    from metatables.api.backend.integrations.credential_keys import FileKeyProvider
    monkeypatch.setattr(credential_keys, "key_provider", lambda *_: FileKeyProvider(tmp_path / "keys"))
    from metatables.api.app.bootstrap import RuntimeBootstrap
    original = RuntimeBootstrap.__init__
    def initialize(self, *args):
        original(self, *args)
        self.saved_path = tmp_path / "runtime-data-sources.json"
    monkeypatch.setattr(RuntimeBootstrap, "__init__", initialize)



@pytest.fixture
def make_local_identity(monkeypatch, tmp_path):
    from mainsequence.code_repository_context import get_git_source_context

    from metatables.api.backend.integrations.local_workspace import LocalWorkspace
    source = get_git_source_context()
    def make(user, scope):
        workspace = LocalWorkspace(scope, source, tmp_path / "metatables.sqlite")
        return LocalIdentity(user, workspace)
    return make


def local_config(**changes: str) -> RuntimeConfig:
    values = {
        "METATABLES_LOCAL_BIND_HOST": "127.0.0.1",
        "METATABLES_LOCAL_BIND_PORT": "18473",
        "METATABLES_LOCAL_LISTENER_FD": "9",
        "METATABLES_LOCAL_TOKEN": TOKEN,
        "METATABLES_LOCAL_ALLOWED_ORIGINS": "http://localhost:8090,http://127.0.0.1:8090",
    }
    values.update(changes)
    return RuntimeConfig.from_environment(values, local_mode=True)


def test_single_local_runtime_switch_and_derived_profile():
    default = RuntimeConfig.from_environment({})
    assert default.local_mode is False
    assert default.profile == "hosted"
    hosted = RuntimeConfig.from_environment({"METATABLES_LOCAL_RUNTIME": "false"})
    assert hosted == default
    local = local_config()
    assert local.local_mode is True
    assert local.profile == "local"


@pytest.mark.parametrize("value", ["", "true", "false", "TRUE", "False", "1", "yes", "local"])
def test_runtime_switch_rejects_values_other_than_true_and_false(value):
    assert RuntimeConfig.from_environment({"METATABLES_LOCAL_RUNTIME": value}).profile == "hosted"


def local_client(config: RuntimeConfig) -> TestClient:
    return TestClient(
        create_app(config),
        base_url=BASE_URL,
        client=("127.0.0.1", 52000),
        headers={"X-MetaTables-Local-Token": TOKEN},
    )


def test_local_startup_resolves_sdk_once_and_pure_routes_need_no_directory(monkeypatch, make_local_identity):
    identity = make_local_identity(uuid4(), uuid4())
    calls = []

    def sdk_identity():
        calls.append(1)
        return identity

    monkeypatch.setattr(runtime, "resolve_sdk_identity", sdk_identity)
    with local_client(local_config()) as client:
        assert client.get("/time-index-table-update-constants").status_code == 200
        assert client.get("/time-index-table-update-constants").status_code == 200
        assert calls == [1]
        assert client.get(
            "/time-index-table-update-constants",
            headers={"X-MainSequence-Caller-Assertion": "forged"},
        ).status_code == 401
        assert client.get(
            "/time-index-table-update-constants", headers={"X-MetaTables-Local-Token": "bad"}
        ).status_code == 401
        assert client.get(
            "/time-index-table-update-constants", headers={"Host": "evil.example"}
        ).status_code == 403
        assert client.get(
            "/time-index-table-update-constants", headers={"Sec-Fetch-Site": "cross-site"}
        ).status_code == 403
        payload = {"table_contract": {}}
        assert client.post("/meta-tables/validate-contract", json=payload).status_code == 422
        assert client.post(
            "/meta-tables/validate-contract", json=payload, headers={"Sec-Fetch-Mode": "cors"}
        ).status_code == 403
        assert client.post(
            "/meta-tables/validate-contract",
            json=payload,
            headers={"Origin": "http://evil.example"},
        ).status_code == 403
        assert client.post(
            "/meta-tables/validate-contract",
            json=payload,
            headers={"Origin": "http://127.0.0.1:8090"},
        ).status_code == 422  # admitted; the contract itself is invalid


def test_browser_uses_api_workspace_without_git_header(monkeypatch, make_local_identity):
    from metatables.api.backend.integrations.local_workspace import source_descriptor

    identity = make_local_identity(uuid4(), uuid4())
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    with local_client(local_config()) as client:
        response = client.get("/runtime-context/", headers={"Sec-Fetch-Site": "same-origin"})
        assert response.status_code == 200
        assert response.json()["git_source"] == source_descriptor(identity.workspace.source)
        assert response.json()["git_source"]["repository_branch"] == identity.workspace.source.repository_branch


def test_shared_api_accepts_clients_from_any_checkout_and_api_commits(monkeypatch, make_local_identity):
    from dataclasses import replace

    from mainsequence import code_repository_context

    identity = make_local_identity(uuid4(), uuid4())
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    with local_client(local_config()) as client:
        assert client.get("/runtime-context/").status_code == 200
        monkeypatch.setattr(code_repository_context, "validate_git_source_context",
                            lambda: replace(identity.workspace.source, commit_sha="b" * 40))
        other = {"repository_root": "/other/checkout", "repository_branch": "another-branch"}
        assert client.get("/runtime-context/", headers={"X-MetaTables-Git-Source": json.dumps(other)}).status_code == 200


def as_person(monkeypatch, client=None):
    """Continue as an ordinary person, as developer-mode admission would admit them:
    admins hold every action (ADR 0024) and the local operator is always one."""
    monkeypatch.setattr("metatables.api.app.auth.boundary.local_operator_is_admin", lambda state: False)
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), False))
    if client is not None:
        client.app.state.runtime.actor_facts_cache._values.clear()


def test_browser_registries_use_real_routes_and_permission_filtered_namespaces(monkeypatch, make_local_identity):
    from metatables.api.backend.persistence.models import Namespace, NamespaceGrant

    identity = make_local_identity(uuid4(), uuid4())
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    with local_client(local_config()) as client:
        migrated = client.post("/runtime-bootstrap/migrate/")
        assert migrated.status_code == 200, migrated.text
        as_person(monkeypatch, client)
        engine = create_engine(identity.workspace.catalog_url)
        try:
            with Session(engine) as session:
                shown, empty, hidden, foreign = [Namespace(
                    data_source_uid=identity.workspace.data_source.uid, name=name,
                ) for name in ("Shown", "Empty", "Hidden", "Foreign")]
                session.add_all((shown, empty, hidden, foreign))
                session.flush()
                session.add_all(NamespaceGrant(namespace_uid=row.uid, principal_kind="user",
                    principal_uid=identity.user_uid, access_level="data_viewer") for row in (empty,))
                namespace_uid, hidden_uid, foreign_uid = shown.uid, hidden.uid, foreign.uid
                for name, granted in (("visible", True), ("inaccessible", False)):
                    table = CatalogRepository(session).register_table(TableRegistration(
                         data_source_uid=identity.workspace.data_source.uid, physical_table_name=name,
                        namespace_uid=shown.uid, identifier=name,
                        management_mode="external_registered", schema_management_mode="external_registered",
                        provisioning_status="active", table_contract={"version": "relational-table.v1",
                            "physical": {"schema": "public", "table_name": name},
                            "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}]},
                    ))
                    if granted:
                        GrantRepository(session).set_table_grant(table_uid=table.uid,
                             principal_kind="user", principal_uid=identity.user_uid, role="data_viewer")
                session.commit()
            page = client.get("/namespaces/?limit=200&offset=0").json()
            assert page["count"] == 2
            assert {row["name"] for row in page["results"]} == {"Empty", "Shown"}
            assert client.get("/namespaces/?limit=1").json()["next"] is not None
            assert client.get(f"/namespaces/?search={namespace_uid}").json()["count"] == 1
            assert client.get(f"/namespaces/{hidden_uid}/").status_code == 404
            assert client.get(f"/namespaces/{foreign_uid}/tables/").status_code == 404
            detail = client.get(f"/namespaces/{namespace_uid}/").json()
            assert detail["relational_table_count"] == 1  # The other table must not leak into counts.
            assert detail["time_index_table_count"] == 0
            tables = client.get(f"/namespaces/{namespace_uid}/tables/?search=visible&kind=relational").json()
            assert tables["count"] == 1
            assert tables["results"][0]["identifier"] == "visible"
            assert client.get(f"/namespaces/{namespace_uid}/tables/?kind=time_index").json()["count"] == 0
            response = client.get("/meta-tables/?limit=25&offset=0&ordering=physical_table_name&q=visible")
            assert response.status_code == 200
            assert response.json()["count"] == 1
            response = client.get("/time-index-table-updates/?limit=25&offset=0&search=visible")
            assert response.status_code == 200
            assert response.json()["count"] == 0
        finally:
            engine.dispose()


def test_local_protected_route_needs_no_seed_and_keeps_current_grant_checks(monkeypatch, tmp_path, make_local_identity):
    environment_uid, user_uid = uuid4(), uuid4()
    identity = make_local_identity(user_uid, environment_uid)
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    as_person(monkeypatch)
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    contract = {
        "version": "relational-table.v1",
        "physical": {"schema": "analytics", "table_name": "orders"},
        "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
    }
    with Session(engine) as session:
        table = CatalogRepository(session).register_table(
            TableRegistration(
                data_source_uid=uuid4(),
                physical_table_name="orders",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                table_contract=contract,
            )
        )
        GrantRepository(session).set_table_grant(
            table_uid=table.uid,
            principal_kind="user",
            principal_uid=user_uid,
            role="data_viewer",
        )
        session.commit()
        table_uid = table.uid
    monkeypatch.setattr(local_actor, "_session_factory", lambda _url, *args: sessionmaker(engine))
    try:
        with local_client(local_config()) as client:
            from dataclasses import replace

            from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
            client.app.state.runtime = replace(client.app.state.runtime, bootstrap=None, binding=RuntimeStorageBinding("sqlite:///fixture", identity.workspace))
            url = f"/meta-tables/{table_uid}/validate-contract"
            headers = {"Origin": "http://localhost:8090"}
            assert client.post(url, json={"table_contract": contract}, headers=headers).status_code == 200
            response = client.post(
                "/meta-tables/filter/",
                json={ "limit": 10},
                headers=headers,
            )
            assert response.status_code == 200
            assert response.json()["count"] == 1
            with Session(engine) as session:

                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            assert client.post(url, json={"table_contract": contract}, headers=headers).status_code == 404
            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=table_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    role="data_viewer",
                )
                pass
                session.commit()
            assert client.post(url, json={"table_contract": contract}, headers=headers).status_code == 200
            assert client.post(url, json={"table_contract": contract}, headers=headers).status_code == 200
    finally:
        engine.dispose()


def test_hosted_verified_caller_needs_no_membership_or_protection_row(monkeypatch, tmp_path,
                                                                     platform_caller_assertions):
    user_uid = uuid4()
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: pytest.fail("SDK called"))
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'hosted.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(local_actor, "_session_factory", lambda _url, *args: sessionmaker(engine))
    try:
        with TestClient(create_app(RuntimeConfig.from_environment({}))) as client:
            from dataclasses import replace

            from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
            client.app.state.runtime = replace(client.app.state.runtime, bootstrap=None, binding=RuntimeStorageBinding("postgresql://fixture/catalog"))
            headers = platform_caller_assertions.headers(user_uid)
            filters = { "limit": 10}
            assert client.post("/meta-tables/filter/", json=filters, headers=headers).status_code == 200
            with Session(engine) as session, session.begin():
                pass
            assert client.post("/meta-tables/filter/", json=filters, headers=headers).status_code == 200
            with Session(engine) as session, session.begin():
                pass
            response = client.post("/meta-tables/filter/", json=filters, headers=headers)
            assert response.status_code == 200
            assert response.json()["count"] == 0
    finally:
        engine.dispose()


def test_local_startup_and_listener_configuration_fail_closed(monkeypatch):
    with pytest.raises(RuntimeError):
        local_config(METATABLES_LOCAL_BIND_HOST="0.0.0.0")
    with pytest.raises(RuntimeError):
        RuntimeConfig.from_environment({}, local_mode=True)
    with pytest.raises(RuntimeError, match="listener configuration"):
        local_config(METATABLES_LOCAL_LISTENER_FD="")
    with pytest.raises(RuntimeError, match="Hosted runtime credentials"):
        local_config(MAINSEQUENCE_AUTH_MODE="runtime_credential")
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: (_ for _ in ()).throw(RuntimeError("SDK unavailable")))
    with pytest.raises(RuntimeError, match="SDK unavailable"):
        with local_client(local_config()):
            pass


def test_local_listener_rejects_non_listening_fd():
    left, right = socket.socketpair()
    try:
        config = local_config(METATABLES_LOCAL_LISTENER_FD=str(left.fileno()))
        with pytest.raises(RuntimeError, match="inherited (socket|listener)"):
            REAL_VALIDATE_LISTENER(config)
    finally:
        left.close()
        right.close()


def test_local_rejects_non_loopback_peer_even_with_token(monkeypatch, make_local_identity):
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: make_local_identity(uuid4(), uuid4()))
    with TestClient(
        create_app(local_config()),
        base_url=BASE_URL,
        client=("192.0.2.4", 52000),
        headers={"X-MetaTables-Local-Token": TOKEN},
    ) as client:
        assert client.get("/time-index-table-update-constants").status_code == 403


def test_hosted_does_not_use_local_sdk_or_accept_unsigned_uid(monkeypatch):
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: pytest.fail("SDK called"))
    with TestClient(create_app(RuntimeConfig.from_environment({}))) as client:
        # Without the platform's trust configuration no caller is ever bound.
        assert getattr(client.app.state, "mainsequence_request_identity", None) is None
        assert client.get("/time-index-table-update-constants", headers={"X-User-UID": str(uuid4())}).status_code == 401


def test_hosted_route_uses_sdk_identity_without_local_fallback(monkeypatch, platform_caller_assertions):
    user_uid = uuid4()
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: pytest.fail("SDK called"))
    with TestClient(create_app(RuntimeConfig.from_environment({}))) as client:
        assert client.get(
            "/time-index-table-update-constants",
            headers={platform_caller_assertions.header: "invalid"},
        ).status_code == 401
        assert client.get(
            "/time-index-table-update-constants",
            headers={"X-User-UID": str(user_uid), "X-MetaTables-Local-Token": TOKEN},
        ).status_code == 401
        assert client.get(
            "/time-index-table-update-constants",
            headers=platform_caller_assertions.headers(user_uid),
        ).status_code == 200


def test_local_runtime_never_installs_request_identity(monkeypatch, make_local_identity,
                                                        platform_caller_assertions):
    # Even a shell that carries a hosted deployment's variables keeps local admission.
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: make_local_identity(uuid4(), uuid4()))
    with local_client(local_config()) as client:
        assert getattr(client.app.state, "mainsequence_request_identity", None) is None
        assert not [entry for entry in client.app.user_middleware
                    if entry.cls.__module__.startswith("mainsequence")]
        assert client.get("/time-index-table-update-constants").status_code == 200
        assert client.get(
            "/time-index-table-update-constants",
            headers=platform_caller_assertions.headers(uuid4()),
        ).status_code == 401  # Caller assertions are still rejected locally.
        assert client.get(
            "/time-index-table-update-constants", headers={"X-MetaTables-Local-Token": "bad"}
        ).status_code == 401
    assert platform_caller_assertions.verified == []


def test_sdk_bearer_mode_would_reject_every_local_launcher_request(monkeypatch, make_local_identity):
    """Why Local keeps its own admission: the SDK's local mode needs a Bearer token
    on every request, and local clients send only the launcher's private token."""
    from mainsequence.server.fastapi import install_request_identity

    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: make_local_identity(uuid4(), uuid4()))
    app = create_app(local_config())
    install_request_identity(app)
    assert app.state.mainsequence_request_identity["mode"] == "local"
    with TestClient(app, base_url=BASE_URL, client=("127.0.0.1", 52000),
                    headers={"X-MetaTables-Local-Token": TOKEN}) as client:
        assert client.get("/time-index-table-update-constants").status_code == 401


def test_sdk_identity_comes_from_authenticated_user_and_git_source(monkeypatch):
    from mainsequence import code_repository_context
    from mainsequence.client.models_user import User

    user_uid = uuid4()
    monkeypatch.setattr(
        User,
        "get_authenticated_user_details",
        classmethod(
            lambda cls: SimpleNamespace(
                uid=str(user_uid),
                is_active=True,
                is_organization_admin=True,
                active_team_uids=[],
            )
        ),
    )
    monkeypatch.setattr(code_repository_context, "resolve_organization_environment_uid",
        lambda *args: pytest.fail("Local identity must not resolve a platform Environment"))
    result = runtime.resolve_sdk_identity()
    assert result.user_uid == user_uid
    assert not hasattr(result, "organization_uid")
    assert not hasattr(result, "environment_uid")
    assert result.workspace.source == code_repository_context.get_git_source_context()


def test_browser_origin_allowlist_is_explicit_and_configurable():
    assert local_config(METATABLES_LOCAL_ALLOWED_ORIGINS='').allowed_origins == frozenset()
    assert local_config(METATABLES_LOCAL_ALLOWED_ORIGINS='http://127.0.0.1:9009').allowed_origins == frozenset({'http://127.0.0.1:9009'})
    for value in ('*', 'https://example.com:9009', 'http://localhost', 'http://localhost:9009/path', 'http://user@localhost:9009'):
        with pytest.raises(RuntimeError, match='allowed origins'):
            local_config(METATABLES_LOCAL_ALLOWED_ORIGINS=value)


@pytest.fixture(autouse=True)
def trusted_platform_admin_for_runtime_lifecycle(monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), True))

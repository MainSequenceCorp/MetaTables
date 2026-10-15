"""The platform-served hosted API installs the SDK request identity; Local never does.

The platform's FastAPI launcher serves an app only when it declares the installed
integration with the deployment's caller mode and public ingress (MetaTables #34).
Assertions are real EdDSA proofs verified by the SDK (see platform_caller_assertions).
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient

from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig

PROJECT = Path(__file__).resolve().parents[2]
# The platform derives the launcher's module path from the workflow's source_path.
ENTRYPOINT = "api/metatables/main.py".replace("/", ".")
ENTRYPOINT_MODULES = ("api.metatables.main", "metatables.api.metatables.main")
PURE_ROUTE = "/time-index-table-update-constants"


@pytest.fixture
def admitted(monkeypatch):
    """Record admitted callers; their facts come from the assertion, never a User lookup."""
    from mainsequence.client.models_user import User

    from metatables.api.app.auth import boundary

    users, logged_user = [], boundary.logged_user

    def record():
        identity = logged_user()
        users.append(UUID(identity.uid))
        return identity

    monkeypatch.setattr(boundary, "logged_user", record)
    monkeypatch.setattr(User, "get_by_uid", classmethod(
        lambda cls, *args, **kwargs: pytest.fail("Hosted admission looked up the caller")))
    return users


def granting(monkeypatch, teams):
    """The teams the catalog's grants name, without a catalog."""
    from metatables.api.app.auth import team_membership

    monkeypatch.setattr(team_membership, "grant_teams", lambda request: frozenset(teams))


@pytest.fixture
def hosted_entrypoint(monkeypatch):
    """Import the module the platform launcher loads, under this test's environment."""
    import metatables.api.metatables as package

    monkeypatch.setattr(package, "main", getattr(package, "main", None), raising=False)
    for name in ENTRYPOINT_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    yield lambda: importlib.import_module("api.metatables.main").app
    for name in ENTRYPOINT_MODULES:
        sys.modules.pop(name, None)


def sdk_middleware(app):
    return [entry for entry in app.user_middleware if entry.cls.__module__.startswith("mainsequence")]


def test_hosted_entrypoint_declares_the_launcher_contract(platform_caller_assertions, hosted_entrypoint):
    app = hosted_entrypoint()
    # Exactly what the launcher's require_request_identity compares before serving.
    assert app.state.mainsequence_request_identity == {
        "installed": True, "mode": "assertion", "public_ingress": (),
    }
    installed = sdk_middleware(app)
    assert len(installed) == 1 and app.user_middleware[0] is installed[0]  # Once, outermost.


@pytest.mark.parametrize(("local_mode", "developer_mode"), [(True, False), (False, True), (True, True)])
def test_local_and_developer_runtimes_never_install_request_identity(platform_caller_assertions,
                                                                     local_mode, developer_mode):
    app = create_app(RuntimeConfig(local_mode=local_mode, developer_mode=developer_mode))
    assert getattr(app.state, "mainsequence_request_identity", None) is None
    assert sdk_middleware(app) == []


def test_hosted_caller_resolves_through_get_logged_user_and_is_verified_once(
        monkeypatch, tmp_path, platform_caller_assertions, admitted):
    from mainsequence.client.models_user import OrganizationEnvironment, User

    user, other = uuid4(), uuid4()
    resolved, get_logged_user = [], User.get_logged_user.__func__

    def logged_user(cls):
        identity = get_logged_user(cls)
        resolved.append(identity.uid)
        return identity

    monkeypatch.setattr(User, "get_logged_user", classmethod(logged_user))
    monkeypatch.setattr(OrganizationEnvironment, "get_by_uid", classmethod(
        lambda cls, uid, timeout=None: SimpleNamespace(
            uid=uid, name="Development", is_production=False, required_repository_branch="main")))
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: false\n")
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=configuration))
    assertion = platform_caller_assertions.sign(user)
    with TestClient(app, base_url="https://metatables.example.test") as client:
        response = client.get("/runtime-context/", headers={
            platform_caller_assertions.header: assertion, "X-User-UID": str(other)})
    assert response.status_code == 200, response.text
    assert response.json()["user_uid"] == str(user)  # Never the unsigned header.
    assert response.json()["hosted_environment"]["uid"] == platform_caller_assertions.environment
    assert resolved == [str(user)] and admitted == [user]
    assert platform_caller_assertions.verified == [assertion]  # Verified once, by the SDK.


@pytest.mark.parametrize("case", [
    "valid", "missing", "garbage", "expired", "other_release", "other_environment",
    "unsigned_uid_only", "bearer_only", "duplicate", "numeric_user_id",
])
def test_hosted_rejects_anonymous_and_invalid_callers_before_admission(platform_caller_assertions,
                                                                       admitted, case):
    proofs, user = platform_caller_assertions, uuid4()
    headers = {
        "valid": lambda: proofs.headers(user),
        "missing": dict,
        "garbage": lambda: {proofs.header: "not-a-caller-assertion"},
        "expired": lambda: proofs.headers(user, iat=1, nbf=1, exp=2),
        "other_release": lambda: proofs.headers(user, aud=f"urn:mainsequence:fapi:{uuid4()}",
                                                resource_release_uid=str(uuid4())),
        "other_environment": lambda: proofs.headers(user, organization_environment_uid=str(uuid4())),
        "unsigned_uid_only": lambda: {"X-User-UID": str(user)},
        "bearer_only": lambda: {"Authorization": "Bearer platform-session-token"},
        "duplicate": lambda: [(proofs.header, proofs.sign(user))] * 2,
        "numeric_user_id": lambda: {**proofs.headers(user), "X-User-Id": "7"},
    }[case]()
    response = TestClient(create_app(RuntimeConfig(local_mode=False))).get(PURE_ROUTE, headers=headers)
    if case == "valid":
        assert response.status_code == 200 and admitted == [user]
    else:
        assert response.status_code == 401
        assert admitted == []


def test_hosted_workload_caller_is_admitted_with_its_signed_facts(platform_caller_assertions, admitted, monkeypatch):
    """Workload Users are never in the platform User directory (MetaTables #37)."""
    from metatables.api.app.auth.boundary import admit_request

    workload, teams = uuid4(), sorted(str(uuid4()) for _ in range(2))
    granted = {teams[0], str(uuid4())}
    app, callers = create_app(RuntimeConfig(local_mode=False)), []
    granting(monkeypatch, granted)

    def record(request: Request):
        callers.append(admit_request(request))
        return callers[-1]

    app.dependency_overrides[admit_request] = record
    client = TestClient(app)
    platform_caller_assertions.members[str(workload)] = set(teams)
    for admin in (False, True):
        response = client.get(PURE_ROUTE, headers=platform_caller_assertions.headers(
            workload, is_organization_admin=admin))
        assert response.status_code == 200, response.text
    # Only teams MetaTables grants name are asked about, once a day per person (SDK #225).
    assert [(caller.user_uid, caller.active_team_uids, caller.is_admin) for caller in callers] == [
        (workload, frozenset({UUID(teams[0])}), admin) for admin in (False, True)]
    assert [(person, set(asked)) for person, asked in platform_caller_assertions.memberships] == [
        (str(workload), granted)]
    assert admitted == [workload, workload]


def test_hosted_delegated_call_reads_as_its_requester_only(platform_caller_assertions, admitted, monkeypatch):
    """An Agent's call for a person has that person's grants, no admin flag, and reads only (ADR 0020)."""
    from metatables.api.app.auth.boundary import admit_request

    agent, person, teams = uuid4(), uuid4(), sorted(str(uuid4()) for _ in range(2))
    app, callers = create_app(RuntimeConfig(local_mode=False)), []
    granting(monkeypatch, set(teams))

    def record(request: Request):
        callers.append(admit_request(request))
        return callers[-1]

    app.dependency_overrides[admit_request] = record
    app.add_api_route("/write-probe/", lambda caller=Depends(admit_request): {}, methods=["POST"])
    client = TestClient(app)
    platform_caller_assertions.members[str(person)] = set(teams)
    requester = {"sub": str(person), "is_organization_admin": True}
    delegated = platform_caller_assertions.headers(agent, is_organization_admin=True, requester=requester)

    assert client.get(PURE_ROUTE, headers=delegated).status_code == 200
    assert (callers[-1].user_uid, callers[-1].active_team_uids, callers[-1].is_admin) == (
        person, frozenset(map(UUID, teams)), False)
    # The person's membership is asked, never the acting application's.
    assert {asked for asked, _ in platform_caller_assertions.memberships} == {str(person)}
    callers.clear()
    response = client.post("/meta-tables/run-query/", headers=delegated,
                           json={"data_source_uid": str(uuid4()), "sql": "select 1"})
    assert response.status_code != 403 and [caller.user_uid for caller in callers] == [person]

    refused = client.post("/write-probe/", headers=delegated)
    assert refused.status_code == 403
    assert refused.json()["detail"] == "A call made for a person by another application can only read."
    assert client.post("/write-probe/", headers=platform_caller_assertions.headers(agent)).status_code == 200
    assert set(admitted) == {agent}


def test_hosted_key_discovery_outage_is_503_without_admission(platform_caller_assertions, admitted):
    platform_caller_assertions.available[0] = False
    response = TestClient(create_app(RuntimeConfig(local_mode=False))).get(
        PURE_ROUTE, headers=platform_caller_assertions.headers(uuid4()))
    assert response.status_code == 503
    assert response.json() == {"detail": "Caller authentication is unavailable."}
    assert admitted == []


def test_hosted_api_without_platform_trust_configuration_admits_no_caller(admitted):
    app = create_app(RuntimeConfig(local_mode=False))
    assert getattr(app.state, "mainsequence_request_identity", None) is None
    client = TestClient(app)
    assert client.get(PURE_ROUTE, headers={"X-User-UID": str(uuid4())}).status_code == 401
    assert client.get(PURE_ROUTE, headers={"Authorization": "Bearer platform-session-token"}).status_code == 401
    assert client.get("/").status_code == 200  # Routes without admission are unchanged.
    assert admitted == []


@pytest.mark.parametrize(("variables", "error"), [
    ({"MAINSEQUENCE_CALLER_AUTH_MODE": "local"}, "accepts only platform caller assertions"),
    ({"MAINSEQUENCE_CALLER_AUTH_MODE": "local", "APP_NAME": "release"}, "Invalid caller authentication mode"),
    ({"APP_NAME": "release"}, "Trusted runtime target configuration is invalid"),
])
def test_hosted_api_refuses_every_caller_mode_but_platform_assertions(monkeypatch, variables, error):
    for name, value in variables.items():
        monkeypatch.setenv(name, str(uuid4()) if value == "release" else value)
    with pytest.raises(RuntimeError, match=error):
        create_app(RuntimeConfig(local_mode=False))


def test_importing_the_factory_builds_no_app_or_request_identity():
    """The local worker imports the factory; a stray platform variable cannot break it."""
    code = "\n".join((
        "import metatables.api.app.development",
        "import metatables.api.app.main as main",
        "from mainsequence.server.caller_assertions import CallerAssertionUnavailable",
        "assert 'app' not in vars(main)",
        "try:",
        "    main.app",
        "except CallerAssertionUnavailable:",
        "    print('default hosted app refused')",
    ))
    result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True,
                            env={**os.environ, "APP_NAME": str(uuid4())}, timeout=120)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("default hosted app refused")


def test_platform_launcher_identity_check_accepts_the_hosted_entrypoint(platform_caller_assertions,
                                                                        hosted_entrypoint):
    """Run with PYTHONPATH=/path/to/PodDeploymentOrchestrator/src; skipped otherwise."""
    launcher_auth = pytest.importorskip("pod_orchestrator.fastapi_auth")
    launcher_auth.require_request_identity(hosted_entrypoint(), public_ingress=())


# The launcher configures process-wide logging when imported, so it runs in a child.
LAUNCHER_RUN = """
import json, os
from unittest.mock import patch
from fastapi.testclient import TestClient
from mainsequence.server.caller_assertions import ASSERTION_HEADER, CallerAssertionVerifier
from metatables.api.app.auth import boundary

CallerAssertionVerifier._fetch_public_keys = lambda verifier: json.loads(os.environ["TEST_CALLER_KEYS"])
admitted = []
def record(logged_user=boundary.logged_user):
    identity = logged_user()
    admitted.append(identity.uid)
    return identity
boundary.logged_user = record
from pod_orchestrator import fastapi_launcher
with patch.object(fastapi_launcher.uvicorn, "run") as run:
    fastapi_launcher.serve_fastapi()
client = TestClient(run.call_args.args[0])
statuses = [client.get(os.environ["TEST_ROUTE"], headers=headers).status_code
            for headers in ({}, {ASSERTION_HEADER: os.environ["TEST_CALLER_ASSERTION"]})]
print("RESULT " + json.dumps({"statuses": statuses, "admitted": admitted}))
"""


def test_platform_launcher_serves_the_hosted_entrypoint(platform_caller_assertions):
    """Run with PYTHONPATH=/path/to/PodDeploymentOrchestrator/src; skipped otherwise."""
    import json
    from importlib.util import find_spec

    if find_spec("pod_orchestrator") is None:
        pytest.skip("PodDeploymentOrchestrator's launcher is not importable.")
    user = uuid4()
    env = {
        **os.environ,
        "FASTAPI_FACTORY_PATH": ENTRYPOINT,
        "FASTAPI_WEBSOCKET_PING_INTERVAL_SECONDS": "20",
        "FASTAPI_WEBSOCKET_PING_TIMEOUT_SECONDS": "20",
        "FASTAPI_WEBSOCKET_MAX_MESSAGE_BYTES": "16777216",
        "FASTAPI_WEBSOCKET_PER_MESSAGE_DEFLATE": "false",
        "FASTAPI_WEBSOCKET_AUTH_SUBPROTOCOL_PREFIX": "mainsequence.ws-ticket.",
        "FASTAPI_CORS_ALLOW_ORIGINS": "",
        "TEST_CALLER_KEYS": json.dumps(platform_caller_assertions.keys),
        "TEST_CALLER_ASSERTION": platform_caller_assertions.sign(user),
        "TEST_ROUTE": PURE_ROUTE,
    }
    result = subprocess.run([sys.executable, "-c", LAUNCHER_RUN], cwd=PROJECT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT ")]
    assert json.loads(lines[-1].removeprefix("RESULT ")) == {"statuses": [401, 200], "admitted": [str(user)]}

"""The hosted entrypoint installs the request identity the platform launcher requires."""

import importlib
from uuid import uuid4

from fastapi.testclient import TestClient
from mainsequence.server import fastapi as sdk_fastapi
from mainsequence.server.caller_assertions import AuthenticatedCaller, InvalidCallerAssertion

import metatables.api.metatables.main as hosted


def test_hosted_entrypoint_installs_sdk_request_identity(monkeypatch):
    for name in ("MAINSEQUENCE_CALLER_AUTH_MODE", "FASTAPI_PUBLIC_INGRESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_NAME", str(uuid4()))

    class Verifier:
        def verify(self, assertion):
            if assertion != "proof":
                raise InvalidCallerAssertion("private implementation detail")
            return AuthenticatedCaller(str(uuid4()), str(uuid4()), str(uuid4()), 1, 2)

    monkeypatch.setattr(sdk_fastapi.CallerAssertionVerifier, "from_environment",
                        classmethod(lambda cls: Verifier()))
    try:
        app = importlib.reload(hosted).app
        assert app.state.mainsequence_request_identity == {
            "installed": True, "mode": "assertion", "public_ingress": ()}
        client = TestClient(app)
        rejected = client.get("/")
        assert rejected.status_code == 401
        assert "private" not in rejected.text
        assert client.get("/", headers={"X-MainSequence-Caller-Assertion": "proof"}).status_code == 200
    finally:
        monkeypatch.undo()
        importlib.reload(hosted)

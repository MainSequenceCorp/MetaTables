"""FastAPI delegates identity verification to the SDK and maps its failures."""

from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from mainsequence.server.caller_assertions import AuthenticatedCaller, CallerAssertionVerifier

from metatables.api.app.auth.caller_assertions import (
    ASSERTION_HEADER,
    CallerAssertionUnavailable,
    InvalidCallerAssertion,
    authenticated_caller,
    configured_verifier,
)


def client_with_verifier(verifier):
    app = FastAPI()
    @app.get("/probe")
    def probe(caller: AuthenticatedCaller = Depends(authenticated_caller)):
        return {"user_uid": caller.user_uid}
    app.dependency_overrides[configured_verifier] = lambda: verifier
    return TestClient(app)


def test_identity_comes_from_sdk_not_unsigned_uid_header():
    user = str(uuid4())
    class Verifier:
        def verify(self, assertion):
            assert assertion == "opaque-proof"
            return AuthenticatedCaller(user, str(uuid4()), str(uuid4()), 1, 2)
    client = client_with_verifier(Verifier())
    response = client.get("/probe", headers={ASSERTION_HEADER: "opaque-proof", "X-User-UID": str(uuid4())})
    assert response.json() == {"user_uid": user}
    assert client.get("/probe", headers={"X-User-UID": user}).status_code == 401


@pytest.mark.parametrize(("exception", "status"), [(InvalidCallerAssertion, 401), (CallerAssertionUnavailable, 503)])
def test_sdk_failures_map_to_safe_http_errors(exception, status):
    class Verifier:
        def verify(self, assertion):
            raise exception("private implementation detail")
    response = client_with_verifier(Verifier()).get("/probe", headers={ASSERTION_HEADER: "proof"})
    assert response.status_code == status
    assert "private" not in response.text


def test_configured_verifier_uses_sdk_configuration_once(monkeypatch):
    calls = []
    expected = object()
    monkeypatch.setattr(CallerAssertionVerifier, "from_environment", lambda: calls.append(1) or expected)
    configured_verifier.cache_clear()
    try:
        assert configured_verifier() is expected
        assert configured_verifier() is expected
        assert calls == [1]
    finally:
        configured_verifier.cache_clear()

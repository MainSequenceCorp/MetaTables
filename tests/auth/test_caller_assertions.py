"""ADR-0046 inbound actor proof at the FastAPI boundary."""

from __future__ import annotations

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from api.app.auth.caller_assertions import (
    ASSERTION_TYPE,
    AuthenticatedCaller,
    CallerAssertionUnavailable,
    CallerAssertionVerifier,
    InvalidCallerAssertion,
    authenticated_caller,
    configured_verifier,
)

USER_UID = "42a688b0-52a1-4c2c-9a35-2f2ff6ba34a6"
RELEASE_UID = "df687829-9cb7-4ca9-ae56-cf11caf5d566"
OTHER_RELEASE_UID = "815c38e4-8b9e-4d58-a1a6-67e537f74fa2"
ENVIRONMENT_UID = "10cb3f65-912f-4597-9ee8-abacb681e106"
OTHER_ENVIRONMENT_UID = "419955d1-5618-420f-955a-12966406862d"
ISSUER = "https://django.example.test"
JWKS_URL = f"{ISSUER}/fastapi/caller-keys/"


def _key_material(kid: str = "current") -> tuple[rsa.RSAPrivateKey, dict[str, str]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return key, {
        "kid": kid,
        "alg": "RS256",
        "use": "sig",
        **{name: jwk[name] for name in ("kty", "n", "e")},
    }


def _assertion(key: rsa.RSAPrivateKey, *, kid: str = "current", **changes: object) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": ISSUER,
        "aud": f"urn:mainsequence:fapi:{RELEASE_UID}",
        "sub": USER_UID,
        "resource_release_uid": RELEASE_UID,
        "organization_environment_uid": ENVIRONMENT_UID,
        "iat": now,
        "nbf": now,
        "exp": now + 120,
    }
    payload.update(changes)
    return jwt.encode(
        payload,
        key,
        algorithm="RS256",
        headers={"kid": kid, "typ": ASSERTION_TYPE},
    )


def _verifier(document: dict[str, object]) -> CallerAssertionVerifier:
    return CallerAssertionVerifier(
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        release_uid=RELEASE_UID,
        environment_uid=ENVIRONMENT_UID,
        fetch_jwks=lambda: document,
    )


def _test_app(verifier: CallerAssertionVerifier | None = None) -> TestClient:
    app = FastAPI()

    @app.get("/probe")
    def probe(caller: AuthenticatedCaller = Depends(authenticated_caller)) -> dict[str, str]:
        return {"user_uid": caller.user_uid}

    if verifier is not None:
        app.dependency_overrides[configured_verifier] = lambda: verifier
    return TestClient(app)


def test_valid_proof_yields_only_the_signed_actor() -> None:
    key, public = _key_material()
    client = _test_app(_verifier({"keys": [public]}))
    response = client.get(
        "/probe",
        headers={
            "X-MainSequence-Caller-Assertion": _assertion(key),
            "X-User-UID": OTHER_RELEASE_UID,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"user_uid": USER_UID}


def test_uid_header_cannot_replace_missing_or_invalid_proof() -> None:
    key, public = _key_material()
    client = _test_app(_verifier({"keys": [public]}))
    assert client.get("/probe", headers={"X-User-UID": USER_UID}).status_code == 401
    assert (
        client.get(
            "/probe",
            headers={"X-User-UID": USER_UID, "X-MainSequence-Caller-Assertion": "forged"},
        ).status_code
        == 401
    )
    assert client.get(
        "/probe",
        headers={"X-MainSequence-Caller-Assertion": _assertion(key, sub=OTHER_RELEASE_UID)},
    ).json() == {"user_uid": OTHER_RELEASE_UID}


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://other.example.test"},
        {"aud": f"urn:mainsequence:fapi:{OTHER_RELEASE_UID}"},
        {"resource_release_uid": OTHER_RELEASE_UID},
        {"organization_environment_uid": OTHER_ENVIRONMENT_UID},
        {"sub": USER_UID.upper()},
        {"exp": int(time.time()) - 1},
        {"exp": int(time.time()) + 1000},
        {"extra": "not in the contract"},
    ],
)
def test_rejects_wrong_scope_expired_or_noncanonical_claims(changes: dict[str, object]) -> None:
    key, public = _key_material()
    verifier = _verifier({"keys": [public]})
    with pytest.raises(InvalidCallerAssertion):
        verifier.verify(_assertion(key, **changes))


def test_rejects_tampered_signature_and_wrong_token_type() -> None:
    key, public = _key_material()
    other_key, _ = _key_material()
    verifier = _verifier({"keys": [public]})
    with pytest.raises(InvalidCallerAssertion):
        verifier.verify(_assertion(other_key))
    bad_type = jwt.encode(
        jwt.decode(_assertion(key), options={"verify_signature": False}),
        key,
        algorithm="RS256",
        headers={"kid": "current", "typ": "JWT"},
    )
    with pytest.raises(InvalidCallerAssertion):
        verifier.verify(bad_type)
    wrong_algorithm = jwt.encode(
        jwt.decode(_assertion(key), options={"verify_signature": False}),
        "unrelated-secret-of-at-least-32-bytes",
        algorithm="HS256",
        headers={"kid": "current", "typ": ASSERTION_TYPE},
    )
    with pytest.raises(InvalidCallerAssertion):
        verifier.verify(wrong_algorithm)


def test_unknown_key_refreshes_and_django_outage_fails_closed() -> None:
    first_key, first_public = _key_material("first")
    second_key, second_public = _key_material("second")
    documents: list[object] = [{"keys": [first_public]}, {"keys": [first_public, second_public]}]
    verifier = CallerAssertionVerifier(
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        release_uid=RELEASE_UID,
        environment_uid=ENVIRONMENT_UID,
        fetch_jwks=lambda: documents.pop(0),
    )
    assert verifier.verify(_assertion(first_key, kid="first")).user_uid == USER_UID
    assert verifier.verify(_assertion(second_key, kid="second")).user_uid == USER_UID

    def unavailable() -> object:
        raise CallerAssertionUnavailable("Django is down")

    verifier_with_outage = CallerAssertionVerifier(
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        release_uid=RELEASE_UID,
        environment_uid=ENVIRONMENT_UID,
        fetch_jwks=unavailable,
    )
    response = _test_app(verifier_with_outage).get(
        "/probe", headers={"X-MainSequence-Caller-Assertion": _assertion(first_key, kid="first")}
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "Caller authentication is unavailable."}


def test_missing_trusted_target_configuration_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("APP_NAME", raising=False)
    monkeypatch.delenv("MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID", raising=False)
    monkeypatch.delenv("MAINSEQUENCE_CALLER_ASSERTION_ISSUER", raising=False)
    monkeypatch.delenv("MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL", raising=False)
    configured_verifier.cache_clear()
    try:
        response = _test_app().get(
            "/probe", headers={"X-MainSequence-Caller-Assertion": "anything"}
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "Caller authentication is unavailable."}
    finally:
        configured_verifier.cache_clear()

"""Explicit fixtures for isolated catalog/client tests."""

import os
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

# Tests never download the search embedding model; semantic tests inject a fake embedder.
os.environ.setdefault("METATABLES_SEARCH_EMBEDDINGS", "off")

# Variables that select hosted caller authentication. Tests never inherit them from
# a developer shell; `platform_caller_assertions` simulates a deployment explicitly.
PLATFORM_CALLER_AUTHENTICATION = (
    "MAINSEQUENCE_CALLER_AUTH_MODE",
    "APP_NAME",
    "FASTAPI_PUBLIC_BASE_URL",
    "MAINSEQUENCE_CALLER_ASSERTION_ISSUER",
    "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL",
)


def pytest_configure(config):
    for name in PLATFORM_CALLER_AUTHENTICATION:
        os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def reused_connections_stay_in_their_test():
    """A reused database connection never reaches the next test (ADR 0022)."""
    yield
    pool = sys.modules.get("metatables.api.backend.backends.connection_pool")
    if pool is not None:
        pool.close_all()
        pool.configure(pool.DEFAULT_CONCURRENCY)


@pytest.fixture(autouse=True)
def kept_runtime_descriptors_stay_in_their_test():
    """A hosted API's runtime descriptor never reaches the next test (MetaTables #106)."""
    yield
    module = sys.modules.get("metatables.client.runtime_context")
    forget = getattr(module, "forget_runtime_context", None)
    if forget is not None:
        forget()


@pytest.fixture
def platform_caller_assertions(monkeypatch):
    """Simulate a hosted deployment's caller trust and sign real caller assertions.

    Sets the variables the platform projects into a hosted FastAPI deployment and
    serves a test Ed25519 key in place of the platform's HTTPS key document, so the
    SDK request identity verifies genuine EdDSA assertions. `verified` records every
    verification and `available` switches key discovery off.
    """
    import jwt
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from mainsequence.server.caller_assertions import (
        ASSERTION_HEADER,
        ASSERTION_TYPE,
        CallerAssertionUnavailable,
        CallerAssertionVerifier,
    )

    issuer = "https://platform.example.test"
    release, environment = str(uuid4()), str(uuid4())
    key = ed25519.Ed25519PrivateKey.generate()
    public = jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key(), as_dict=True)
    document = {"keys": [{"kid": "test-key", "alg": "EdDSA", "use": "sig",
                          **{name: public[name] for name in ("kty", "crv", "x")}}]}
    fetches, verified, available = [], [], [True]

    def fetch_public_keys(verifier):
        fetches.append(verifier.jwks_url)
        if not available[0]:
            raise CallerAssertionUnavailable("Caller public keys are unavailable.")
        return document

    real_verify = CallerAssertionVerifier.verify

    def verify(verifier, assertion):
        verified.append(assertion)
        return real_verify(verifier, assertion)

    monkeypatch.setattr(CallerAssertionVerifier, "_fetch_public_keys", fetch_public_keys)
    monkeypatch.setattr(CallerAssertionVerifier, "verify", verify)
    from mainsequence.client import User

    memberships = []
    # The teams each person belongs to, by person UID: the platform's answer to
    # its membership check (SDK #225). Assertions name no teams.
    members = {}

    def team_memberships(person_uid, team_uids, assertion):
        memberships.append((person_uid, tuple(team_uids)))
        return set(team_uids) & set(members.get(person_uid, ()))

    monkeypatch.setattr(User, "_team_memberships", classmethod(lambda cls, *args: team_memberships(*args)))
    env = {
        "MAINSEQUENCE_CALLER_AUTH_MODE": "assertion",
        "MAINSEQUENCE_CALLER_ASSERTION_ISSUER": issuer,
        "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL": issuer + "/fastapi/caller-keys/",
        "APP_NAME": release,
        "MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID": environment,
        "FASTAPI_PUBLIC_BASE_URL": "https://metatables.example.test",
        "FASTAPI_PUBLIC_INGRESS": "[]",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def sign(user, **claims):
        now = int(time.time())
        payload = {
            "iss": issuer, "aud": f"urn:mainsequence:fapi:{release}", "sub": str(user),
            "resource_release_uid": release, "organization_environment_uid": environment,
            "iat": now, "nbf": now, "exp": now + 120,
            # The caller fact the platform signs into every assertion.
            "is_organization_admin": False,
        }
        payload.update(claims)
        return jwt.encode(payload, key, algorithm="EdDSA",
                          headers={"kid": "test-key", "typ": ASSERTION_TYPE})

    return SimpleNamespace(
        env=env, release=release, environment=environment, header=ASSERTION_HEADER,
        sign=sign, headers=lambda user, **claims: {ASSERTION_HEADER: sign(user, **claims)},
        keys=document, fetches=fetches, verified=verified, available=available,
        memberships=memberships, members=members,
    )


@pytest.fixture
def stub_git_source(monkeypatch, tmp_path):
    """SDK Git facts for tests that must also run from an unpacked distribution."""
    from mainsequence import code_repository_context

    source = code_repository_context.GitCodeRepositorySourceContext(
        tmp_path / "checkout",
        "https://example.test/team/repository",
        "test",
        "refs/heads/test",
        "a" * 40,
    )
    monkeypatch.setattr(code_repository_context, "get_git_source_context", lambda **kw: source)
    monkeypatch.setattr(code_repository_context, "validate_git_source_context", lambda: source)
    return source


@pytest.fixture
def stub_source_metadata(monkeypatch):
    from metatables.api.app.routes import table_response

    class Provider:
        def metadata(self, uid, **scope):
            return SimpleNamespace(
                uid=uid,
                class_type="postgresql",
                status="AVAILABLE",
                storage_access_mode="read_write",
                display_name="Fixture DataSource",
                extra_arguments={},
            )

    monkeypatch.setattr(table_response, "response_data_source_provider", lambda request: Provider())

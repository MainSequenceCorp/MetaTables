"""A catalog outage during an authorized data read fails closed without SQL details."""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from api.app.auth.boundary import trusted_actor_facts
from api.app.main import create_app
from api.app.runtime import RuntimeConfig
from api.backend.domain.permission_rules import TrustedActorFacts


def test_authorized_table_query_returns_secret_safe_503_on_catalog_outage(monkeypatch):
    app = create_app(RuntimeConfig(local_mode=False, profile="hosted"))
    actor = TrustedActorFacts(
        user_uid=uuid4(),
        organization_uid=uuid4(),
        environment_uid=uuid4(),
        user_active=True,
        active_team_uids=frozenset(),
    )

    class UnavailableCatalog:
        def scalar(self, _statement):
            raise OperationalError("SELECT secret_password", {}, Exception("secret_password"))

    class UnavailableSessionFactory:
        def __call__(self):
            class Context:
                def __enter__(self):
                    return UnavailableCatalog()

                def __exit__(self, *_args):
                    return False

            return Context()

    monkeypatch.setattr("api.app.auth.local_actor.catalog_database_url", lambda: "test-url")
    monkeypatch.setattr(
        "api.app.auth.local_actor._session_factory", lambda _url: UnavailableSessionFactory()
    )
    app.dependency_overrides[trusted_actor_facts] = lambda: actor
    with TestClient(app) as client:
        response = client.post(
            f"/meta-tables/{uuid4()}/validate-contract",
            json={},
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "MetaTables catalog is unavailable."}
    assert "secret_password" not in response.text

"""A catalog outage during an authorized data read fails closed without SQL details."""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.domain.permission_rules import TrustedActorFacts


def test_authorized_table_query_returns_secret_safe_503_on_catalog_outage(monkeypatch, caplog):
    app = create_app(RuntimeConfig(local_mode=False))
    actor = TrustedActorFacts(
        user_uid=uuid4(),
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

    monkeypatch.setattr(
        "metatables.api.app.auth.local_actor._session_factory", lambda _url, _allow_sqlite: UnavailableSessionFactory()
    )
    app.dependency_overrides[trusted_actor_facts] = lambda: actor
    with TestClient(app) as client:
        from dataclasses import replace

        from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
        client.app.state.runtime = replace(client.app.state.runtime, bootstrap=None, binding=RuntimeStorageBinding("postgresql://fixture/catalog"))
        response = client.post(
            f"/meta-tables/{uuid4()}/validate-contract",
            json={},
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "MetaTables catalog is unavailable."}
    assert "secret_password" not in response.text
    # The client sees a safe message; the server log keeps the original traceback.
    logged = [record for record in caplog.records if record.name == "metatables.api"]
    assert logged and logged[-1].levelname == "ERROR"
    assert isinstance(logged[-1].exc_info[1].__cause__, OperationalError)

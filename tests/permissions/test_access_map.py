"""A namespace's access map shows only what the caller could already read."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    MetaTableForeignKey,
    UpdateNode,
    UpdateTableDependency,
)


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'access-map.db'}")
    Base.metadata.create_all(engine)
    ids = SimpleNamespace(**{name: uuid4() for name in (
        "prices_team", "trading_team", "hidden_team", "prices_job", "trading_api", "retired", "stranger")})
    with Session(engine) as session:
        catalog, grants = CatalogRepository(session), GrantRepository(session)
        source = uuid4()
        prices, trading, secret = (catalog.get_or_create_namespace(data_source_uid=source, name=name)[0] for name in ("prices", "trading", "secret"))

        def table(name, namespace):
            return catalog.register_table(TableRegistration(
                data_source_uid=source, physical_table_name=name.replace(".", "__"), identifier=name,
                namespace_uid=namespace.uid, management_mode="external_registered",
                schema_management_mode="external_registered", provisioning_status="active")).uid

        ids.daily, ids.intraday = table("prices.daily_close", prices), table("prices.intraday", prices)
        ids.orders, ids.audit = table("trading.orders", trading), table("secret.audit", secret)
        ids.prices = prices.uid
        for team, namespace, edit in ((ids.prices_team, prices, True), (ids.trading_team, prices, False),
                                      (ids.hidden_team, prices, False), (ids.trading_team, trading, True)):
            grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind="team", principal_uid=team, role=("editor" if edit else "data_viewer"))
        grants.set_table_grant(table_uid=ids.daily, principal_kind="user", principal_uid=ids.retired, role="owner")
        session.add_all([
            MetaTableForeignKey(source_table_uid=ids.orders, target_table_uid=ids.daily, name="orders_close_fk"),
            MetaTableForeignKey(source_table_uid=ids.audit, target_table_uid=ids.intraday, name="audit_fk"),
        ])
        update = UpdateNode(output_table_uid=ids.orders, update_hash="orders")
        session.add(update)
        session.flush()
        session.add(UpdateTableDependency(update_uid=update.uid, upstream_table_uid=ids.intraday))
        session.commit()

    app = create_app()

    def sessions():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = sessions
    caller = [AdmittedCaller(ids.trading_api, active_team_uids=frozenset({ids.trading_team}))]
    app.dependency_overrides[admit_request] = lambda: caller[0]
    route = "metatables.api.app.routes.access_map"
    monkeypatch.setattr(f"{route}.readable_teams", lambda uids: ({
        ids.prices_team: {"name": "prices-development", "members": {str(ids.prices_job)}},
        ids.trading_team: {"name": "trading-development", "members": {str(ids.trading_api)}},
    }, [ids.hidden_team]))
    monkeypatch.setattr(f"{route}.directory_candidates", lambda: ([
        {"uid": str(ids.prices_job), "name": "prices migrations (Job workload)", "identity_type": "workload"},
        {"uid": str(ids.trading_api), "name": "trading API (Release workload)", "identity_type": "workload"},
        {"uid": str(ids.stranger), "name": "Unrelated person", "identity_type": "person"},
    ], []))
    monkeypatch.setattr(f"{route}.granted_workload_candidates", lambda uids: [])
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, caller=caller, ids=ids)
    engine.dispose()


def test_access_map_shows_grants_teams_and_members(catalog):
    ids = catalog.ids
    body = catalog.http.get(f"/namespaces/{ids.prices}/access-map/").json()
    assert body["namespace"] == {"uid": str(ids.prices), "name": "prices"}
    assert body["viewer"] == {"user_uid": str(ids.trading_api), "team_uids": [str(ids.trading_team)]}
    assert [(t["name"], t["viewer_role"], t["related"]) for t in body["tables"]] == [
        ("prices.daily_close", "data_viewer", False), ("prices.intraday", "data_viewer", False)]
    assert body["table_count"] == 2 and body["tables_truncated"] is False
    assert body["relationships"] == []
    assert sorted((g["target_kind"], g["principal_uid"], g["role"]) for g in body["grants"]) == sorted([
        ("namespace", str(ids.prices_team), "editor"), ("namespace", str(ids.trading_team), "data_viewer"),
        ("namespace", str(ids.hidden_team), "data_viewer"), ("table", str(ids.retired), "owner")])
    principals = {p["uid"]: p for p in body["principals"]}
    assert principals[str(ids.prices_job)]["name"] == "prices migrations (Job workload)"
    assert principals[str(ids.trading_team)]["name"] == "trading-development"
    # A granted person or Team outside the caller's directory stays unnamed, and
    # nobody unrelated to the namespace is listed.
    assert principals[str(ids.retired)]["name"] is None
    assert principals[str(ids.hidden_team)]["name"] is None
    assert str(ids.stranger) not in principals
    assert body["unreadable_team_uids"] == [str(ids.hidden_team)]
    assert sorted((m["team_uid"], m["user_uid"]) for m in body["memberships"]) == sorted([
        (str(ids.prices_team), str(ids.prices_job)), (str(ids.trading_team), str(ids.trading_api))])


def test_access_map_relationships_keep_only_visible_ends(catalog):
    ids = catalog.ids
    body = catalog.http.get(f"/namespaces/{ids.prices}/access-map/", params={"relationships": True}).json()
    assert [(r["kind"], r["source_table_uid"], r["target_table_uid"]) for r in body["relationships"]] == [
        ("foreign_key", str(ids.orders), str(ids.daily)), ("update_input", str(ids.intraday), str(ids.orders))]
    related = [t for t in body["tables"] if t["related"]]
    assert [(t["name"], t["namespace_name"], t["viewer_role"]) for t in related] == [
        ("trading.orders", "trading", "editor")]
    # Related tables bring no grants of their own into the map.
    assert str(ids.orders) not in {g["target_uid"] for g in body["grants"]}


def test_access_map_hides_namespaces_the_caller_cannot_see(catalog):
    ids = catalog.ids
    catalog.caller[0] = AdmittedCaller(ids.stranger)
    assert catalog.http.get(f"/namespaces/{ids.prices}/access-map/").status_code == 404

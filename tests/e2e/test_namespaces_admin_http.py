"""Namespace HTTP reads enforce grants before filtering, counting, and paging."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import create_app
from api.app.runtime import RuntimeConfig
from api.backend.domain.catalog_rules import TableRegistration
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, MetaTableInheritedGrant, Namespace


@pytest.fixture
def namespaces_app(tmp_path, stub_source_metadata):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    env, user, team = (uuid4() for _ in range(3))
    with Session(engine) as session:
        pass
        members = ActorMembershipRepository(session)
        members.set_team(team_uid=team, active=True)
        members.set_team_membership(team_uid=team, user_uid=user, member=True)
        rows = {}
        for name, environment in (
            ("Alpha", env), ("Beta", env), ("Hidden", env),
            ("Other workspace", uuid4()),
        ):
            row = Namespace(name=name)
            session.add(row)
            session.flush()
            rows[name] = row.uid
        for name, principal_kind, principal_uid in (
            ("Alpha", "user", user), ("Beta", "team", team),
        ):
            GrantRepository(session).set_namespace_grant(
                namespace_uid=rows[name], principal_kind=principal_kind, principal_uid=principal_uid,
                can_view=True, can_edit=False,
            )
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig.from_environment({}))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user)
    try:
        with TestClient(app) as http:
            yield SimpleNamespace(http=http, engine=engine, env=env,
                                  user=user, team=team, rows=rows)
    finally:
        engine.dispose()


def add_table(f, *, namespace="Alpha", name="prices", visible=True):
    with Session(f.engine) as session:
        table = CatalogRepository(session).register_table(TableRegistration(
             data_source_uid=uuid4(),
            physical_table_name=name, namespace_uid=f.rows[namespace],
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
        ))
        if visible:
            GrantRepository(session).set_table_grant(
                table_uid=table.uid, principal_kind="user", principal_uid=f.user, can_view=True, can_edit=False,
            )
        else:
            session.execute(delete(MetaTableInheritedGrant).where(
                MetaTableInheritedGrant.meta_table_uid == table.uid
            ))
        session.commit()
        return table.uid


def test_namespace_list_search_paging_and_slash_alias(namespaces_app):
    f = namespaces_app
    for path in ("/namespaces", "/namespaces/"):
        response = f.http.get(path, follow_redirects=False)
        assert response.status_code == 200
        assert response.json()["count"] == 2
        assert [row["name"] for row in response.json()["results"]] == ["Alpha", "Beta"]
    first = f.http.get("/namespaces/?limit=1&offset=0&ordering=-name").json()
    assert first["results"][0]["name"] == "Beta"
    assert first["count"] == 2 and first["next"] and first["previous"] is None
    second = f.http.get(first["next"]).json()
    assert second["results"][0]["name"] == "Alpha"
    assert second["previous"] and second["next"] is None
    assert f.http.get("/namespaces/?search=ALP").json()["count"] == 1
    assert f.http.get(f"/namespaces/?search={f.rows['Beta']}").json()["count"] == 1
    assert f.http.get("/namespaces/?search=absent").json()["count"] == 0


def test_namespace_detail_and_counts_exclude_hidden_tables(namespaces_app):
    f = namespaces_app
    add_table(f, name="visible")
    add_table(f, name="hidden", visible=False)
    response = f.http.get(f"/namespaces/{f.rows['Alpha']}/")
    assert response.status_code == 200
    assert response.json()["relational_table_count"] == 1
    assert response.json()["time_index_table_count"] == 0
    assert f.http.get("/namespaces/").json()["results"][0]["relational_table_count"] == 1


def test_namespace_tables_filter_page_and_project_real_rows(namespaces_app):
    f = namespaces_app
    first = add_table(f, name="prices")
    add_table(f, name="volumes")
    add_table(f, name="secret", visible=False)
    add_table(f, namespace="Beta", name="other_namespace")
    path = f"/namespaces/{f.rows['Alpha']}/tables/"
    response = f.http.get(path + "?limit=1&offset=0")
    assert response.status_code == 200
    page = response.json()
    assert page["count"] == 2 and page["next"] and len(page["results"]) == 1
    second = f.http.get(page["next"]).json()
    assert second["previous"] and second["next"] is None
    assert second["results"][0]["uid"] != page["results"][0]["uid"]
    filtered = f.http.get(path + "?search=prices&kind=relational").json()
    assert filtered["count"] == 1 and filtered["results"][0]["uid"] == str(first)
    assert f.http.get(path + "?kind=time_index").json()["count"] == 0


def test_namespace_visible_through_table_grant_and_revocation(namespaces_app):
    f = namespaces_app
    add_table(f, namespace="Hidden")
    assert f.http.get(f"/namespaces/{f.rows['Hidden']}/").status_code == 200
    with Session(f.engine) as session:
        ActorMembershipRepository(session).set_team_membership(
            team_uid=f.team, user_uid=f.user, member=False
        )
        session.commit()
    assert f.http.get(f"/namespaces/{f.rows['Beta']}/").status_code == 404
    assert f.http.get("/namespaces/").json()["count"] == 2


@pytest.mark.parametrize("name", ["Hidden", "Other workspace"])
def test_namespace_detail_and_tables_hide_ungranted_or_foreign_objects(namespaces_app, name):
    f = namespaces_app
    for suffix in ("/", "/tables/"):
        assert f.http.get(f"/namespaces/{f.rows[name]}{suffix}").status_code == 404


@pytest.mark.parametrize("query", ["limit=0", "offset=-1", "limit=bad", "ordering=invalid"])
def test_namespace_list_rejects_invalid_queries(namespaces_app, query):
    assert namespaces_app.http.get("/namespaces/?" + query).status_code == 422


@pytest.mark.parametrize("query", ["kind=invalid", "limit=0", "offset=-1", "limit=bad"])
def test_namespace_tables_reject_invalid_queries(namespaces_app, query):
    f = namespaces_app
    assert f.http.get(f"/namespaces/{f.rows['Alpha']}/tables/?{query}").status_code == 422

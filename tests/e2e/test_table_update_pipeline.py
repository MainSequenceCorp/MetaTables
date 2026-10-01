"""Pipeline links follow actual registration and current object visibility."""

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_update_pipeline import router
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base
from metatables.api.backend.persistence.updates import UpdateRepository


def test_pipeline_links_visibility_and_revocation(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid, source_uid = uuid4(), uuid4()
    actor = TrustedActorFacts(user_uid, True, frozenset())
    tables, updates = {}, {}
    with Session(engine) as session:
        catalog, grants, repository = CatalogRepository(session), GrantRepository(session), UpdateRepository(session)
        for name in ("root", "first", "hidden", "behind_hidden", "consumer", "update_consumer", "unrelated", "table_input", "isolated"):
            table = catalog.register_table(TableRegistration(
                data_source_uid=source_uid, physical_table_name=name,
                management_mode="external_registered", schema_management_mode="external_registered",
                provisioning_status="active", time_index=TimeIndexSpec(
                    time_index_name="time", index_names=("time",), columns_by_name={"time": "timestamptz"},
                ),
            ))
            tables[name] = table.uid
            if name not in {"table_input", "isolated"}:
                update = repository.register_update(output_table_uid=table.uid, update_hash=name,
                    build_configuration={"configuration_schema_version": 2,
                        "table_updater_class_import_path": {"module": "example", "qualname": name + "Updater"}})
                updates[name] = update.uid
            if name != "hidden":
                grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                                       can_view=True, can_edit=False)
        updates["second"] = repository.register_update(output_table_uid=tables["root"], update_hash="second",
            build_configuration={"configuration_schema_version": 2,
                "table_updater_class_import_path": {"module": "example", "qualname": "secondUpdater"}}).uid
        repository.add_upstream_update(update_uid=updates["root"], upstream_uid=updates["first"])
        repository.add_upstream_update(update_uid=updates["root"], upstream_uid=updates["hidden"])
        repository.add_upstream_update(update_uid=updates["hidden"], upstream_uid=updates["behind_hidden"])
        repository.add_upstream_table(update_uid=updates["root"], table_uid=tables["table_input"])
        repository.add_upstream_table(update_uid=updates["consumer"], table_uid=tables["root"])
        # A consumer linked directly to the producer must be reachable when the
        # graph is rooted at that update, even without a table-read dependency.
        repository.add_upstream_update(update_uid=updates["update_consumer"], upstream_uid=updates["root"])
        session.commit()

    service = FastAPI()
    service.include_router(router)
    service.dependency_overrides[trusted_actor_facts] = lambda: actor

    def session_override():
        with Session(engine) as session:
            yield session

    service.dependency_overrides[catalog_session] = session_override
    with TestClient(service) as client:
        path = f"/meta-tables/{tables['root']}/update-graph/"
        response = client.get(path)
        assert response.status_code == 200
        graph = response.json()
        ids = {node["id"] for node in graph["nodes"]}
        assert graph["root_id"] == f"table:{tables['root']}"
        assert ids == {*(f"table:{tables[name]}" for name in ("root", "first", "consumer", "update_consumer", "table_input")),
                       *(f"update:{updates[name]}" for name in ("root", "first", "second", "consumer", "update_consumer"))}
        edges = {(edge["source"], edge["target"], edge["kind"]) for edge in graph["edges"]}
        assert (f"update:{updates['first']}", f"update:{updates['root']}", "depends_on") in edges
        assert (f"table:{tables['table_input']}", f"update:{updates['root']}", "reads") in edges
        assert (f"update:{updates['second']}", f"table:{tables['root']}", "writes") in edges
        assert len(edges) == 9
        for source, target, _kind in edges:
            assert source in ids and target in ids
        for direction, expected_tables, expected_updates in (
            ("upstream", ("root", "first", "table_input"), ("root", "first", "second")),
            ("downstream", ("root", "consumer", "update_consumer"), ("root", "consumer", "update_consumer")),
        ):
            response = client.get(path, params={"direction": direction})
            assert response.status_code == 200
            directed = response.json()
            assert directed["root_id"] == f"table:{tables['root']}"
            assert {node["id"] for node in directed["nodes"]} == {
                *(f"table:{tables[name]}" for name in expected_tables),
                *(f"update:{updates[name]}" for name in expected_updates),
            }
        for direction, expected_tables, expected_updates in (
            ("upstream", ("first", "table_input"), ("root", "first")),
            ("downstream", ("root", "consumer", "update_consumer"), ("root", "consumer", "update_consumer")),
            ("both", ("root", "first", "table_input", "consumer", "update_consumer"),
             ("root", "first", "consumer", "update_consumer")),
        ):
            response = client.get(path, params={"direction": direction, "update_uid": str(updates["root"])})
            assert response.status_code == 200
            directed = response.json()
            assert directed["root_id"] == f"update:{updates['root']}"
            directed_ids = {node["id"] for node in directed["nodes"]}
            assert directed_ids == {
                *(f"table:{tables[name]}" for name in expected_tables),
                *(f"update:{updates[name]}" for name in expected_updates),
            }
            for edge in directed["edges"]:
                assert edge["source"] in directed_ids and edge["target"] in directed_ids
            if direction == "downstream":
                assert {"source": f"update:{updates['root']}", "target": f"update:{updates['update_consumer']}",
                        "kind": "depends_on"} in directed["edges"]
        assert client.get(path, params={"direction": "sideways"}).status_code == 422
        assert client.get(path, params={"update_uid": "not-a-uuid"}).status_code == 422
        assert client.get(path, params={"update_uid": str(uuid4())}).status_code == 404
        assert client.get(path, params={"update_uid": str(updates["first"])}).status_code == 404
        assert client.get(f"/meta-tables/{tables['hidden']}/update-graph/").status_code == 404
        assert client.get(f"/meta-tables/{uuid4()}/update-graph/").status_code == 404
        isolated = client.get(f"/meta-tables/{tables['isolated']}/update-graph/").json()
        assert len(isolated["nodes"]) == 1 and isolated["edges"] == []
        with Session(engine) as session:
            grants = GrantRepository(session)
            grants.set_table_grant(table_uid=tables["hidden"], principal_kind="user", principal_uid=user_uid,
                                   can_view=True, can_edit=False)
            session.commit()
        expanded = client.get(path).json()
        assert f"update:{updates['behind_hidden']}" in {node["id"] for node in expanded["nodes"]}
        with Session(engine) as session:
            GrantRepository(session).revoke_table_grant(table_uid=tables["root"], principal_kind="user", principal_uid=user_uid)
            session.commit()
        assert client.get(path).status_code == 404
        assert client.get(path, params={"direction": "downstream", "update_uid": str(updates["root"])}).status_code == 404
    engine.dispose()

"""The public update client reads only locally visible dependency nodes."""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, TimeIndexTable, UpdateDetails
from api.backend.persistence.updates import UpdateRepository
from metatables import TimeIndexMetaTable, TimeIndexTableUpdate, TimeIndexTableUpdateDetails


def test_priority_client_filters_hidden_nodes_and_tracks_revocation(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, data_source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        catalog.set_environment_protection(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            protected=False,
        )
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        grants = GrantRepository(session)
        updates = UpdateRepository(session)
        nodes = {}
        tables = {}
        for name in ("root", "first", "hidden", "deep", "behind_hidden"):
            table = catalog.register_table(
                TableRegistration(
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    data_source_uid=data_source_uid,
                    physical_table_name=name,
                    management_mode="external_registered",
                    schema_management_mode="external_registered",
                    provisioning_status="active",
                    time_index=TimeIndexSpec(
                        time_index_name="observation_time",
                        index_names=("observation_time",),
                        columns_by_name={"observation_time": "timestamptz"},
                    ),
                )
            )
            node = updates.register_update(
                output_table_uid=table.uid,
                update_hash=name,
                build_configuration={
                    "configuration_schema_version": 2,
                    "table_updater_class_import_path": {"module": "example", "qualname": name}
                },
            )
            nodes[name] = node.uid
            tables[name] = table.uid
            if name != "hidden":
                grants.set_table_grant(
                    table_uid=table.uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
        updates.add_upstream_update(update_uid=nodes["root"], upstream_uid=nodes["first"])
        updates.add_upstream_update(update_uid=nodes["root"], upstream_uid=nodes["hidden"])
        updates.add_upstream_update(update_uid=nodes["first"], upstream_uid=nodes["deep"])
        updates.add_upstream_update(update_uid=nodes["hidden"], upstream_uid=nodes["deep"])
        updates.add_upstream_update(
            update_uid=nodes["hidden"], upstream_uid=nodes["behind_hidden"]
        )
        session.get(TimeIndexTable, tables["root"]).index_stats = {
            "_GLOBAL_": {"observation_time": "2026-01-01T00:00:00Z"},
            "index_progress": {"root": "2026-01-01T00:00:00Z"},
            "index_min": {"root": "2025-01-01T00:00:00Z"},
            "multi_index_column_stats": {
                "value": {
                    "min": "2025-01-01T00:00:00Z",
                    "max": "2026-01-01T00:00:00Z",
                }
            },
        }
        session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(
                TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test"
            )
            monkeypatch.setattr(
                TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object())
            )
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type,
                    urlsplit(url).path,
                    json=(payload or {}).get("json"),
                    params=(payload or {}).get("params"),
                ),
            )
            public_node = TimeIndexTableUpdate.model_construct(
                uid=str(nodes["root"]), update_hash="root"
            )
            frame = public_node.get_all_dependencies_update_priority()
            assert set(frame["update_node_uid"]) == {
                str(nodes["first"]),
                str(nodes["deep"]),
            }
            assert "hidden" not in set(frame["source_class_name"])
            assert str(nodes["behind_hidden"]) not in set(frame["update_node_uid"])
            assert frame.set_index("update_node_uid").loc[str(nodes["deep"]), "depth"] == 2
            assert frame.set_index("update_node_uid").loc[
                str(nodes["first"]), "update_priority"
            ] == 1

            monkeypatch.setattr(TimeIndexMetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(
                TimeIndexMetaTable, "build_session", classmethod(lambda cls: object())
            )
            public_table = TimeIndexMetaTable(
                uid=str(tables["root"]),
                management_mode="external_registered",
                physical_table_name="root",
            )
            statistics = public_table.get_data_updates()
            assert statistics.global_index_progress["observation_time"].year == 2026
            assert statistics.index_progress["root"].year == 2026
            assert statistics.multi_index_column_stats["value"]["max"].year == 2026

            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=tables["hidden"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
                session.commit()
            assert set(public_node.get_all_dependencies_update_priority()["update_node_uid"]) == {
                str(nodes["first"]),
                str(nodes["hidden"]),
                str(nodes["deep"]),
                str(nodes["behind_hidden"]),
            }

            with Session(engine) as session:
                GrantRepository(session).revoke_table_grant(
                    table_uid=tables["root"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            response = client.get(
                f"/time-index-table-updates/{nodes['root']}/get-all-dependencies-update-priority/"
            )
            assert response.status_code == 404
            assert client.get(
                f"/time-index-meta-tables/{tables['root']}/get-stats/"
            ).status_code == 404
            details_path = f"/time-index-table-update-details/{nodes['root']}/"
            assert client.patch(details_path, json={"update_priority": 3}).status_code == 404
            assert client.post(
                "/table-update-runs/",
                json={"time_index_table_update_uid": str(nodes["root"])},
            ).status_code == 404
            start_path = f"/time-index-table-updates/{nodes['root']}/set-start-of-execution/"
            assert client.patch(start_path, json={"trace_id": "denied"}).status_code == 404

            # View access alone cannot mutate the graph. Restore a view grant
            # first, then an edit grant for the mirrored public client method.
            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=tables["root"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
                session.commit()
            assert client.delete(
                f"/time-index-table-updates/{nodes['root']}/dependencies/"
            ).status_code == 404
            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=tables["root"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=True,
                )
                session.commit()
            cleared = public_node.clear_dependencies()
            assert cleared == {
                "uid": str(nodes["root"]),
                "cleared_update_dependency_count": 2,
                "cleared_table_dependency_count": 0,
                "ogm_dependencies_linked": False,
                "all_dependencies_update_priority": None,
            }
            assert public_node.get_all_dependencies_update_priority().empty
            assert public_node.clear_dependencies()["cleared_update_dependency_count"] == 0

            monkeypatch.setattr(
                TimeIndexTableUpdateDetails, "ROOT_URL", "https://metatables.test"
            )
            monkeypatch.setattr(
                TimeIndexTableUpdateDetails,
                "build_session",
                classmethod(lambda cls: object()),
            )
            patched = TimeIndexTableUpdateDetails.patch_for_table_update_uid(
                str(nodes["root"]), update_priority=3, active_update_status="U"
            )
            assert patched.table_update_uid == str(nodes["root"])
            assert patched.update_priority == 3
            assert patched.active_update_status == "U"
            assert patched.last_update is not None
            assert client.patch(details_path, json={"update_priority": None}).status_code == 422
            assert client.patch(details_path, json={"unexpected": True}).status_code == 422

            run = TimeIndexTableUpdate.create_table_update_run(
                time_index_table_update_uid=str(nodes["root"]), trace_id="manual-run"
            )
            assert run.table_update_uid == str(nodes["root"])
            assert run.trace_id == "manual-run"
            assert run.updated_by_user_uid == str(user_uid)
            assert run.update_time_start is not None

            batch_path = "/time-index-table-updates/batch-set-end-of-execution/"
            denied_batch = client.patch(
                batch_path,
                json={
                    "update_map": {
                        "root": {"update_priority": 7},
                        "first": {"update_priority": 5},
                    }
                },
            )
            assert denied_batch.status_code == 404
            with Session(engine) as session:
                assert session.get(UpdateDetails, nodes["root"]).update_priority == 3

            update_path = f"/time-index-table-updates/{nodes['root']}/update-dependencies/"
            table_path = f"/time-index-table-updates/{nodes['root']}/table-dependencies/"
            assert client.post(
                update_path, json={"upstream_update_uid": str(nodes["first"])}
            ).status_code == 404
            assert client.post(
                table_path, json={"time_index_meta_table_uid": str(tables["hidden"])}
            ).status_code == 404
            with Session(engine) as session:
                for name in ("first", "hidden"):
                    GrantRepository(session).set_table_grant(
                        table_uid=tables[name],
                        organization_uid=organization_uid,
                        environment_uid=environment_uid,
                        principal_kind="user",
                        principal_uid=user_uid,
                        can_view=True,
                        can_edit=True,
                    )
                session.commit()
            assert public_node.connect_update_dependency(str(nodes["first"])) is None
            assert public_node.connect_update_dependency(str(nodes["first"])) is None
            assert public_node.connect_table_dependency(str(tables["hidden"])) is None
            assert public_node.connect_table_dependency(str(tables["hidden"])) is None
            assert TimeIndexTableUpdate.batch_set_end_of_execution(
                {"root": {"update_priority": 7}, "first": {"update_priority": 5}}
            ) is None
            with Session(engine) as session:
                assert session.get(UpdateDetails, nodes["root"]).update_priority == 7
                assert session.get(UpdateDetails, nodes["first"]).update_priority == 5
            assert client.patch(
                batch_path,
                json={"update_map": {"root": {"unexpected": True}}},
            ).status_code == 422
            cycle = client.post(
                f"/time-index-table-updates/{nodes['first']}/update-dependencies/",
                json={"upstream_update_uid": str(nodes["root"])},
            )
            assert cycle.status_code == 409
            final_clear = public_node.clear_dependencies()
            assert final_clear["cleared_update_dependency_count"] == 1
            assert final_clear["cleared_table_dependency_count"] == 1

            started = public_node.set_start_of_execution(trace_id="execution-1")
            assert started.table_update_uid == str(nodes["root"])
            assert started.trace_id == "execution-1"
            assert started.update_statistics is not None
            with Session(engine) as session:
                assert session.get(UpdateDetails, nodes["root"]).active_update is True
            assert client.patch(start_path, json={"trace_id": "again"}).status_code == 409
            end_path = f"/time-index-table-updates/{nodes['root']}/set-end-of-execution/"
            assert client.patch(
                end_path,
                json={"table_update_run_uid": str(run.uid), "error_on_update": False},
            ).status_code == 409
            assert client.patch(
                end_path,
                json={"table_update_run_uid": str(started.uid)},
            ).status_code == 422
            finished = public_node.set_end_of_execution(
                str(started.uid), error_on_update=False, threaded_request=False
            )
            assert finished.status_code == 200
            assert finished.json()["metadata"]["uid"] == str(nodes["root"])
            assert finished.json()["metadata"]["update_details"]["active_update"] is False
            assert finished.json()["table_update_run"]["uid"] == str(started.uid)
            assert finished.json()["table_update_run"]["update_time_end"] is not None
            assert public_node.set_end_of_execution(
                str(started.uid), error_on_update=False, threaded_request=False
            ).status_code == 200
            assert client.patch(
                end_path,
                json={"table_update_run_uid": str(started.uid), "error_on_update": True},
            ).status_code == 409
            completed_history = TimeIndexTableUpdate.create_table_update_run(
                time_index_table_update_uid=str(nodes["root"]),
                update_time_end=datetime.now(timezone.utc),
            )
            assert client.patch(
                end_path,
                json={
                    "table_update_run_uid": str(completed_history.uid),
                    "error_on_update": False,
                },
            ).status_code == 409
            with Session(engine) as session:
                assert session.get(UpdateDetails, nodes["root"]).active_update is False
                assert str(session.get(UpdateDetails, nodes["root"]).execution_run_uid) == started.uid
            updated = public_node.set_last_update_index_time_from_update_stats(
                multi_index_stats={
                    "_GLOBAL_": {
                        "min": "2026-02-01T00:00:00Z",
                        "max": "2026-02-03T00:00:00Z",
                    },
                    "index_progress": {"root": "2026-02-03T00:00:00Z"},
                    "index_min": {"root": "2026-02-01T00:00:00Z"},
                },
                multi_index_column_stats={
                    "value": {
                        "min": "2024-01-01T00:00:00Z",
                        "max": "2026-02-03T00:00:00Z",
                    }
                },
            )
            assert updated.uid == str(nodes["root"])
            assert updated.output_table == str(tables["root"])
            assert public_table.get_data_updates().global_index_progress["max"].day == 3
            stats_path = (
                f"/time-index-table-updates/{nodes['root']}/"
                "set-last-update-index-time-from-update-stats/"
            )
            assert client.post(stats_path, json={"data": "not-base64"}).status_code == 422
            with Session(engine) as session:
                assert session.get(TimeIndexTable, tables["root"]).index_stats["_GLOBAL_"]["max"].startswith("2026-02-03")
            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=tables["root"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
                session.commit()
            assert client.patch(
                end_path,
                json={"table_update_run_uid": str(started.uid), "error_on_update": False},
            ).status_code == 404
            assert client.post(stats_path, json={"data": "not-base64"}).status_code == 404
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()

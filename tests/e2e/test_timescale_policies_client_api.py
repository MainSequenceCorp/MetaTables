"""Timescale policy routes authorize in the catalog and journal each change (ADR 0015)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables import TimeIndexMetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes.timescale_policies import (
    data_source_provider,
    timescale_jobs_reader,
    timescale_policy_reader,
    timescale_policy_writer,
)
from metatables.api.backend.backends.timescale import TimescaleError
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, DataSource, PhysicalOperation
from metatables.api.backend.persistence.models import MetaTable as StoredTable
from metatables.api.backend.persistence.table_response import project_meta_tables


def _job(job_id, kind, hypertable, status="Scheduled"):
    return {
        "job_id": job_id, "kind": kind, "proc_name": f"policy_{kind}", "table_uid": None,
        "table_identifier": None, "hypertable_schema": "public" if hypertable else None,
        "hypertable_name": hypertable, "scheduled": True, "status": status,
        "schedule_interval": "1 day", "last_run_status": None, "last_run_started_at": None,
        "last_successful_finish": None, "next_start": "2026-10-03T00:00:00+00:00",
        "total_runs": 0, "total_failures": 0, "last_error": None,
    }


def _state(retention_after=None):
    empty = {"after": None, "schedule_interval": None, "initial_start": None,
             "timezone": None, "job_id": None}
    return {
        "eligibility": {"eligible": True, "reason": None, "timescale_version": "2.17.2"},
        "compression": empty,
        "retention": {**empty, "after": retention_after, "job_id": 1001 if retention_after else None},
        "compression_settings": {"segmentby": ["asset"], "orderby": "observed_at DESC"},
        "compression_stats": None,
        "jobs": [_job(1001, "retention", "prices")] if retention_after else [],
    }


@pytest.fixture
def catalog(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    writer, reader, source_uid = uuid4(), uuid4(), uuid4()
    with Session(engine) as session:
        session.add(DataSource(uid=source_uid, created_by_user_uid=writer, display_name="ts",
                               class_type="timescale_db", configuration={}))
        table = CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=source_uid, physical_table_name="prices",
            management_mode="platform_managed", schema_management_mode="alembic_managed",
            provisioning_status="active", migration_package="example",
            migration_namespace="data", migration_provider_key="example:data",
            time_index=TimeIndexSpec(
                time_index_name="observed_at", index_names=("observed_at", "asset"),
                columns_by_name={"observed_at": "datetime", "asset": "str"},
            ),
        ))
        for user, edit in ((writer, True), (reader, False)):
            GrantRepository(session).set_table_grant(
                table_uid=table.uid, principal_kind="user", principal_uid=user, role=("owner" if edit else "data_viewer"),
            )
        session.commit()
        table_uid = table.uid
    yield SimpleNamespace(engine=engine, writer=writer, reader=reader,
                          source_uid=source_uid, table_uid=table_uid)
    app.dependency_overrides.clear()
    engine.dispose()


def _serve(catalog, *, user, kind="timescale_db", admin=False, writes=None, read=None, jobs=None):
    source = SimpleNamespace(uid=catalog.source_uid, class_type=kind, status="AVAILABLE",
                             storage_access_mode="read_write",
                             connection=SimpleNamespace(default_schema="public"))

    def override_session():
        with Session(catalog.engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=admin)
    app.dependency_overrides[data_source_provider] = lambda: SimpleNamespace(get=lambda uid: source)
    app.dependency_overrides[timescale_policy_reader] = lambda: read or (lambda **_: _state())
    app.dependency_overrides[timescale_policy_writer] = lambda: (
        lambda **kwargs: (writes if writes is not None else []).append(kwargs)
    )
    app.dependency_overrides[timescale_jobs_reader] = lambda: jobs or (
        lambda **_: {"timescale_version": "2.17.2", "jobs": []}
    )
    return source


def test_writer_sets_policies_through_the_client_and_the_change_is_journaled(catalog, monkeypatch):
    from metatables.models import base

    writes = []
    applied = {"retention": None}

    def read(**kwargs):
        assert kwargs["schema"] == "public" and kwargs["identity_dimensions"] == ("asset",)
        return _state(applied["retention"])

    def write(**kwargs):
        writes.append(kwargs)
        applied["retention"] = kwargs["retention"].after

    _serve(catalog, user=catalog.writer, read=read)
    app.dependency_overrides[timescale_policy_writer] = lambda: write
    with TestClient(app) as client:
        monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
        monkeypatch.setattr(TimeIndexMetaTable, "build_session", classmethod(lambda cls: object()))
        monkeypatch.setattr(
            base, "data_request",
            lambda *, r_type, url, payload=None, **_kwargs: client.request(
                r_type, urlsplit(url).path, json=(payload or {}).get("json")
            ),
        )
        public = TimeIndexMetaTable(uid=str(catalog.table_uid), management_mode="platform_managed",
                                    physical_table_name="prices")
        assert public.get_timescale_policies()["can_edit"] is True
        result = public.set_timescale_policies(retention={"after": "30 days"})
    assert result["retention"]["after"] == "30 days"
    assert result["jobs"][0]["table_uid"] == str(catalog.table_uid)
    assert writes[0]["compression"].after is None
    assert writes[0]["time_index_name"] == "observed_at"
    with Session(catalog.engine) as session:
        operation = session.scalar(select(PhysicalOperation))
        assert (operation.operation_kind, operation.status) == ("timescale_policy", "applied")
        assert operation.requested_by_user_uid == catalog.writer


def test_failed_policy_change_is_journaled_with_its_code(catalog):
    _serve(catalog, user=catalog.writer)

    def reject(**_kwargs):
        raise TimescaleError("timescale_retention_not_after_compression", status_code=422)

    app.dependency_overrides[timescale_policy_writer] = lambda: reject
    with TestClient(app) as client:
        response = client.put(
            f"/meta-tables/{catalog.table_uid}/timescale-policies/",
            json={"compression": {"after": "30 days"}, "retention": {"after": "7 days"}},
        )
    assert response.status_code == 422
    assert response.json()["detail"] == "timescale_retention_not_after_compression"
    with Session(catalog.engine) as session:
        operation = session.scalar(select(PhysicalOperation))
        assert (operation.status, operation.safe_error_code) == (
            "failed", "timescale_retention_not_after_compression"
        )


def test_readers_see_policies_but_cannot_change_them(catalog):
    writes = []
    _serve(catalog, user=catalog.reader, writes=writes)
    with TestClient(app) as client:
        assert client.get(f"/meta-tables/{catalog.table_uid}/timescale-policies/").json()[
            "can_edit"
        ] is False
        denied = client.put(
            f"/meta-tables/{catalog.table_uid}/timescale-policies/",
            json={"compression": {"after": None}, "retention": {"after": "30 days"}},
        )
    assert denied.status_code == 403 and writes == []


def test_policies_exist_only_on_timescale_sources(catalog):
    _serve(catalog, user=catalog.writer, kind="postgresql")
    with TestClient(app) as client:
        response = client.get(f"/meta-tables/{catalog.table_uid}/timescale-policies/")
    assert response.status_code == 404
    with Session(catalog.engine) as session:
        table = session.get(StoredTable, catalog.table_uid)
        actor = TrustedActorFacts(user_uid=catalog.writer, user_active=True,
                                  active_team_uids=frozenset())
        for kind, expected in (("timescale_db", True), ("postgresql", False)):
            source = SimpleNamespace(class_type=kind, status="AVAILABLE",
                                     storage_access_mode="read_write", display_name=None)
            item = project_meta_tables(session, rows=(table,), actor=actor,
                                       sources={catalog.source_uid: source})[0]
            assert item["capabilities"]["timescale_policies"] is expected


def test_jobs_are_limited_to_readable_tables_unless_admin(catalog):
    jobs = [_job(1001, "retention", "prices", "Failed"), _job(1, "other", None)]
    reader = lambda **_: {"timescale_version": "2.17.2", "jobs": jobs}
    other_user = uuid4()
    for user, admin, visible in ((catalog.reader, False, [1001]), (other_user, False, []),
                                 (other_user, True, [1001, 1])):
        _serve(catalog, user=user, admin=admin, jobs=reader)
        with TestClient(app) as client:
            page = client.get(f"/data-sources/{catalog.source_uid}/timescale-jobs/").json()
        assert [job["job_id"] for job in page["jobs"]] == visible
        if user == catalog.reader:
            assert page["jobs"][0]["table_uid"] == str(catalog.table_uid)
            assert (page["policy_count"], page["failed_count"]) == (1, 1)

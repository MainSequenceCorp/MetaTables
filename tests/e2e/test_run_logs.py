"""Actual SQLite bootstrap, SDK logger, JSONL files and permission-checked HTTP."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
import structlog.contextvars as cvars
from mainsequence.logconf import logger
from sqlalchemy import select

from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import UpdateRun
from metatables.api.backend.persistence.updates import UpdateRepository
from metatables.contracts.log import LogCapture
from metatables.local.run_logs import LocalLogWriter, ensure_store, store_path
from metatables.updaters.run_logging import run_log_context
from metatables.updaters.runner import UpdateRunner
from tests.auth.test_runtime_bootstrap import bootstrap_client


@pytest.fixture
def log_app(bootstrap_client, monkeypatch):
    monkeypatch.setattr(
        "metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), True)
    )
    http, path, make = bootstrap_client
    response = http.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 200, response.text
    state = http.app.state.runtime
    with state.bootstrap.factory() as session:
        table = CatalogRepository(session).register_table(
            TableRegistration(
                data_source_uid=state.workspace.data_source.uid,
                physical_table_name="log_example",
                identifier="log_example",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                time_index=TimeIndexSpec(
                    time_index_name="time_index",
                    index_names=("time_index",),
                    columns_by_name={"time_index": "datetime"},
                ),
            )
        )
        GrantRepository(session).set_table_grant(
            table_uid=table.uid,
            principal_kind="user",
            principal_uid=state.identity.user_uid,
            role="owner",
        )
        update = UpdateRepository(session).register_update(
            output_table_uid=table.uid,
            update_hash="logs",
            build_configuration={
                "configuration_schema_version": 2,
                "table_updater_class_import_path": {"module": "example", "qualname": "Producer"},
            },
        )
        table_uid, update_uid = table.uid, update.uid
        session.commit()
    return SimpleNamespace(
        http=http, path=path, make=make, state=state, table_uid=table_uid, update_uid=update_uid
    )


def start(f):
    response = f.http.patch(
        f"/time-index-table-updates/{f.update_uid}/set-start-of-execution/", json={}
    )
    assert response.status_code == 201, response.text
    return SimpleNamespace(**response.json()["table_update_run"])


def emit(f, run, message="example.produced", fail=False, update_uid=None, table_uid=None):
    with run_log_context(
        run,
        update_uid=update_uid or f.update_uid,
        output_table_uid=table_uid or f.table_uid,
        update_hash="logs",
        execution_uid="execution",
    ):
        logger.info(message, data={"metatables": {"sample": 5}, "password": "do-not-return"})
        if fail:
            raise RuntimeError("example producer failed")


def test_runner_capture_history_filter_pagination_restart_and_revocation(log_app, monkeypatch):
    f = log_app
    from metatables.models import base
    from metatables.models.updates import TimeIndexTableUpdate

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18793")
    monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(
        base,
        "make_request",
        lambda *, r_type, url, payload=None, **kw: f.http.request(
            r_type,
            urlsplit(url).path,
            json=(payload or {}).get("json"),
            params=(payload or {}).get("params"),
        ),
    )
    model = TimeIndexTableUpdate.model_construct(uid=str(f.update_uid), update_hash="logs")
    updater = SimpleNamespace(
        logger=logger,
        output_table_uid=str(f.table_uid),
        update_hash="logs",
        update_manager=SimpleNamespace(
            table_update=SimpleNamespace(
                uid=model.uid,
                set_start_of_execution=model.set_start_of_execution,
                set_end_of_execution=lambda **kw: model.set_end_of_execution(
                    threaded_request=False, **kw
                ),
            ),
            set_table_update_lazy=lambda **kw: None,
        ),
        run_post_update_routines=lambda **kw: None,
    )
    runner = UpdateRunner([updater])

    def produce(run, stats):
        for index in range(4):
            logger.info("example.produced", sample=index, password="do-not-return")
        return False, "result"

    monkeypatch.setattr(runner, "_execute_started_update", produce)
    assert runner._start_update() == (False, "result")
    history = f.http.get(
        "/table-update-runs/", params={"table_update_uid": str(f.update_uid)}
    ).json()
    run = history["results"][0]
    assert run["update_time_end"] and not run["error_on_update"]
    assert run["log_capture"]["mode"] == "local"
    assert list(store_path(f.path).rglob("*.jsonl"))
    from metatables.models.updates import TableUpdateRun

    monkeypatch.setattr(TableUpdateRun, "build_session", classmethod(lambda cls: object()))
    item = TableUpdateRun.model_construct(uid=run["uid"])
    assert len(item.get_logs(event="example.produced").rows) == 4
    assert len(model.get_logs(event="example.produced").rows) == 4
    query = {"event": "example.produced", "limit": 2}
    url = f"/table-update-runs/{run['uid']}/logs/"
    first = f.http.get(url, params=query)
    assert first.status_code == 200, first.text
    page = first.json()
    assert page["availability"] == "available" and len(page["rows"]) == 2
    assert all(row["context"]["operation_uid"] == run["uid"] for row in page["rows"])
    assert "do-not-return" not in first.text
    second = f.http.get(url, params={**query, "cursor": page["next_cursor"]}).json()
    assert len(second["rows"]) == 2 and second["next_cursor"] is None
    assert {row["uid"] for row in page["rows"]}.isdisjoint(row["uid"] for row in second["rows"])
    assert (
        f.http.get(
            url, params={**query, "event": "other", "cursor": page["next_cursor"]}
        ).status_code
        == 422
    )
    with f.make() as restarted:
        response = restarted.get(url, params={"event": "example.produced"})
        assert len(response.json()["rows"]) == 4
    # As an ordinary person: admins hold every action (ADR 0024).
    monkeypatch.setattr("metatables.api.app.auth.boundary.local_operator_is_admin", lambda state: False)
    f.state.actor_facts_cache.seed(f.state.identity.user_uid, (frozenset(), False), expires_at=float("inf"))
    with f.state.bootstrap.factory() as session:
        GrantRepository(session).revoke_table_grant(
            table_uid=f.table_uid, principal_kind="user", principal_uid=f.state.identity.user_uid
        )
        session.commit()
    assert f.http.get(url, params={**query, "cursor": page["next_cursor"]}).status_code == 404


def test_invocation_logs_merge_the_readable_attempts_of_one_invocation(log_app, monkeypatch):
    f = log_app
    standalone = start(f)
    emit(f, standalone, "standalone.produced")
    assert f.http.patch(f"/time-index-table-updates/{f.update_uid}/set-end-of-execution/",
        json={"table_update_run_uid": standalone.uid, "error_on_update": False}).status_code == 200
    alone = f.http.get(f"/table-update-runs/{standalone.uid}/invocation-logs/").json()
    assert {row["run_uid"] for row in alone["rows"]} == {standalone.uid}
    with f.state.bootstrap.factory() as session:
        table = CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=f.state.workspace.data_source.uid, physical_table_name="log_upstream",
            identifier="log_upstream", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active",
            time_index=TimeIndexSpec(time_index_name="time_index", index_names=("time_index",),
                                     columns_by_name={"time_index": "datetime"})))
        GrantRepository(session).set_table_grant(table_uid=table.uid, principal_kind="user",
            principal_uid=f.state.identity.user_uid,
            role="owner")
        repository = UpdateRepository(session)
        upstream = repository.register_update(output_table_uid=table.uid, update_hash="upstream",
            build_configuration={"configuration_schema_version": 2,
                                 "table_updater_class_import_path": {"module": "example", "qualname": "Upstream"}})
        repository.add_upstream_update(update_uid=f.update_uid, upstream_uid=upstream.uid)
        upstream_table, upstream_uid = table.uid, upstream.uid
        session.commit()
    trace = str(uuid4())

    def admit(update_uid, **payload):
        response = f.http.patch(f"/time-index-table-updates/{update_uid}/set-start-of-execution/",
                                json={"admission_uid": str(uuid4()), "execution_uid": trace, **payload})
        assert response.status_code == 201, response.text
        return SimpleNamespace(**response.json()["table_update_run"])

    # The first start carries the plan; the head starts in that invocation after its dependency.
    dependency = admit(upstream_uid, graph_plan={"update_tree": True, "update_only_tree": False, "nodes": [
        {"update_uid": str(f.update_uid), "update_hash": "logs", "upstream_update_uids": [str(upstream_uid)]},
        {"update_uid": str(upstream_uid), "update_hash": "upstream"}]})
    emit(f, dependency, "upstream.produced", update_uid=upstream_uid, table_uid=upstream_table)
    assert f.http.patch(f"/time-index-table-updates/{upstream_uid}/set-end-of-execution/", json={
        "table_update_run_uid": dependency.uid, "error_on_update": False}).status_code == 200
    root = admit(f.update_uid, invocation_uid=dependency.invocation_uid)
    emit(f, root, "root.produced")
    url = f"/table-update-runs/{dependency.uid}/invocation-logs/"
    page = f.http.get(url).json()
    assert [(row["run_uid"], row["event"]) for row in page["rows"] if row["event"].endswith(".produced")] == [
        (dependency.uid, "upstream.produced"), (root.uid, "root.produced")]
    assert [row["timestamp"] for row in page["rows"]] == sorted(row["timestamp"] for row in page["rows"])
    assert set(page["run_statuses"]) == {root.uid, dependency.uid}
    assert f.http.get(f"/table-update-runs/{root.uid}/invocation-logs/").json()["rows"] == page["rows"]
    narrowed = f.http.get(url, params={"run_uid": root.uid, "limit": 1}).json()
    assert {row["run_uid"] for row in narrowed["rows"]} == {root.uid} and narrowed["next_cursor"]
    rest = f.http.get(url, params={"run_uid": root.uid, "limit": 1, "cursor": narrowed["next_cursor"]})
    assert rest.status_code == 200 and rest.json()["rows"][0]["run_uid"] == root.uid
    assert f.http.get(url, params={"run_uid": standalone.uid}).status_code == 422
    # As an ordinary person: admins hold every action (ADR 0024).
    monkeypatch.setattr("metatables.api.app.auth.boundary.local_operator_is_admin", lambda state: False)
    f.state.actor_facts_cache.seed(f.state.identity.user_uid, (frozenset(), False), expires_at=float("inf"))
    with f.state.bootstrap.factory() as session:
        GrantRepository(session).revoke_table_grant(table_uid=upstream_table, principal_kind="user",
                                                    principal_uid=f.state.identity.user_uid)
        session.commit()
    limited = f.http.get(f"/table-update-runs/{root.uid}/invocation-logs/").json()
    assert {row["run_uid"] for row in limited["rows"]} == {root.uid}
    assert f.http.get(url).status_code == 404


def test_failed_producer_keeps_failure_record_and_restores_context(log_app):
    f, previous = log_app, cvars.get_contextvars()
    run = start(f)
    with pytest.raises(RuntimeError, match="producer failed"):
        emit(f, run, fail=True)
    assert cvars.get_contextvars() == previous
    page = f.http.get(f"/table-update-runs/{run.uid}/logs/", params={"level": "error"}).json()
    assert [row["event"] for row in page["rows"]] == ["metatables.update.failed"]
    assert "example producer failed" in page["rows"][0]["context"]["exception"]


def test_runner_preserves_original_exception_if_completion_reporting_fails(monkeypatch):
    def fail_completion(**kwargs):
        raise RuntimeError("completion service unavailable")

    run = SimpleNamespace(uid=str(uuid4()), log_capture={"mode": "unavailable"})
    updater = SimpleNamespace(logger=logger, output_table_uid=str(uuid4()), update_hash="failure",
        update_manager=SimpleNamespace(table_update=SimpleNamespace(uid=str(uuid4()),
            set_start_of_execution=lambda **kw: run, set_end_of_execution=fail_completion)))
    runner = UpdateRunner([updater])

    def fail_calculation(*args):
        raise ValueError("original calculation failure")

    monkeypatch.setattr(runner, "_execute_started_update", fail_calculation)
    with pytest.raises(ValueError, match="original calculation failure"):
        runner._start_update()


def test_rotation_partial_records_and_expired_cursor(log_app, monkeypatch):
    f = log_app
    monkeypatch.setattr("metatables.local.run_logs.MAX_SEGMENT_BYTES", 400)
    run = start(f)
    emit(f, run)
    root = Path(run.log_capture["directory"]) / run.uid
    files = list(root.glob("*.jsonl"))
    assert len(files) > 1
    with files[-1].open("ab") as stream:
        stream.write(b'{"unfinished":')
    url = f"/table-update-runs/{run.uid}/logs/"
    first = f.http.get(url, params={"limit": 1}).json()
    assert first["next_cursor"]
    files[0].unlink()
    assert f.http.get(url, params={"limit": 1, "cursor": first["next_cursor"]}).status_code == 410


def test_destroy_invalidates_stale_writers_and_deletes_only_owned_logs(log_app):
    f = log_app
    run = start(f)
    capture = LogCapture.model_validate(run.log_capture)
    writer = LocalLogWriter(capture, run.uid)
    writer.write(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "before",
            "operation_uid": run.uid,
        }
    )
    other = ensure_store(f.path.with_name("other.sqlite"), str(uuid4()))
    assert (
        f.http.patch(
            f"/time-index-table-updates/{f.update_uid}/set-end-of-execution/",
            json={"table_update_run_uid": run.uid, "error_on_update": False},
        ).status_code
        == 200
    )
    response = f.http.post(
        "/runtime-bootstrap/destroy-local/", json={"path": str(f.path), "confirmation": "DESTROY"}
    )
    assert response.status_code == 200, response.text
    assert not store_path(f.path).exists() and Path(other.directory).exists()
    with pytest.raises((OSError, RuntimeError)):
        writer.write({"event": "late"})
    assert not store_path(f.path).exists()
    assert f.http.post("/runtime-bootstrap/migrate/").status_code == 200
    fresh = ensure_store(f.path, str(f.state.workspace.uid))
    assert fresh.store_uid != capture.store_uid
    with pytest.raises(RuntimeError):
        writer.write({"event": "late-after-reinitialize"})


@pytest.mark.parametrize(
    "query",
    [
        {"offset": 0},
        {"search": "word"},
        {"limit": 0},
        {"level": "bad"},
        {"directory": "/tmp"},
        {"start_time": "invalid"},
    ],
)
def test_query_validation(log_app, query):
    f = log_app
    run = start(f)
    assert f.http.get(f"/table-update-runs/{run.uid}/logs/", params=query).status_code == 422


def hosted_client(f, monkeypatch):
    """The Python client against this API served as a hosted runtime."""
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    from metatables.models import base
    from metatables.models.updates import TableUpdateRun, TimeIndexTableUpdate

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18793")
    for model in (TableUpdateRun, TimeIndexTableUpdate):
        monkeypatch.setattr(model, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(
        base, "make_request",
        lambda *, r_type, url, payload=None, **kw: f.http.request(
            r_type, urlsplit(url).path,
            json=(payload or {}).get("json"), params=(payload or {}).get("params")),
    )
    f.http.app.state.runtime = replace(f.state, config=replace(f.state.config, local_mode=False))
    # Keep the same fixture identity admission while the API serves as hosted.
    f.http.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=f.state.identity.user_uid
    )
    return TableUpdateRun, TimeIndexTableUpdate


def platform(monkeypatch, get):
    """Stand in for the platform's Job run read; returns the calls it received."""
    asked = []

    def job_run(**query):
        asked.append(query)
        return get(**query)

    monkeypatch.setattr("mainsequence.client.models_helpers.JobRun.get", job_run)
    return asked


def hosted_line(run_uid, event, seconds_ago=1, **fields):
    return {"occurred_at": (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat(),
            "operation_uid": run_uid, "event": event, "level": "info", **fields}


def test_the_hosted_api_returns_the_job_run_and_the_client_reads_the_platform(log_app, monkeypatch):
    f = log_app
    run = start(f)
    job_run_uid = str(uuid4())
    with f.state.bootstrap.factory() as session:
        session.get(UpdateRun, UUID(run.uid)).log_capture = {"mode": "hosted", "job_run_uid": job_run_uid}
        session.commit()
    TableUpdateRun, TimeIndexTableUpdate = hosted_client(f, monkeypatch)
    reads = []

    def logs(**query):
        reads.append(query)
        return SimpleNamespace(next_cursor=None, rows=[
            hosted_line(run.uid, "hosted.produced", data={"metatables": {"example": 1}}, password="x"),
            {"operation_uid": "unrelated", "event": "must not leak"},
        ])

    asked = platform(monkeypatch, lambda **query: SimpleNamespace(get_logs=logs))

    # The API reads nothing from the platform (ADR 0035): it names the Job run.
    answer = f.http.get(f"/table-update-runs/{run.uid}/logs/", params={"event": "hosted.produced"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["rows"] == [] and answer.json()["availability"] == "platform"
    assert answer.json()["run_statuses"] == {run.uid: "platform"}
    assert answer.json()["job_run_uids"] == {run.uid: job_run_uid}
    assert asked == [] and reads == []

    # The client reads the Job run with its own session, filtered to the run.
    page = TableUpdateRun.model_construct(uid=run.uid).get_logs(event="hosted.produced")
    assert [row.event for row in page.rows] == ["hosted.produced"]
    assert page.availability == "available" and page.run_statuses == {run.uid: "available"}
    assert asked == [{"uid": job_run_uid}]
    assert reads[0]["operation_uid"] == run.uid and reads[0]["event"] == "hosted.produced"
    assert "password" not in page.rows[0].model_dump_json()
    # The update's read selects its runs in the API and reads them the same way.
    update = TimeIndexTableUpdate.model_construct(uid=str(f.update_uid), update_hash="logs")
    assert [row.run_uid for row in update.get_logs().rows] == [run.uid]

    # A platform outage is an error of this read, and says nothing of the cause.
    def down(**query):
        raise RuntimeError("provider down; credentials must not leak")

    platform(monkeypatch, down)
    outage = TableUpdateRun.model_construct(uid=run.uid).get_logs()
    assert outage.availability == "error" and outage.rows == []
    assert "credentials" not in outage.model_dump_json()

    # A Job run the caller may not read: the platform answers it as one that does not
    # exist, or refuses its logs. Either is the caller's own access, not an outage.
    from mainsequence.client.exceptions import PermissionDeniedError
    from mainsequence.client.utils import DoesNotExist

    def not_shown(**query):
        raise DoesNotExist("JobRun matching query does not exist.")

    def logs_refused(**query):
        raise PermissionDeniedError("You do not have permission to read these logs.")

    for refusal in (not_shown, lambda **query: SimpleNamespace(get_logs=logs_refused)):
        platform(monkeypatch, refusal)
        refused = TableUpdateRun.model_construct(uid=run.uid).get_logs()
        assert refused.availability == "access_required" and refused.rows == []
        assert refused.run_statuses == {run.uid: "access_required"}

    # A run with no Job run has no hosted logs, and the platform is not asked.
    with f.state.bootstrap.factory() as session:
        session.get(UpdateRun, UUID(run.uid)).log_capture = None
        session.commit()
    asked = platform(monkeypatch, not_shown)
    none = TableUpdateRun.model_construct(uid=run.uid).get_logs()
    assert none.availability == "unavailable" and none.job_run_uids == {} and asked == []


def test_a_platform_read_pages_from_the_clients_own_snapshot(log_app, monkeypatch):
    from metatables.client import platform_logs

    f = log_app
    run = start(f)
    with f.state.bootstrap.factory() as session:
        session.get(UpdateRun, UUID(run.uid)).log_capture = {"mode": "hosted", "job_run_uid": str(uuid4())}
        session.commit()
    TableUpdateRun, _ = hosted_client(f, monkeypatch)
    lines = [hosted_line(run.uid, "hosted.produced", seconds_ago=5 - index, sample=index) for index in range(3)]
    asked = platform(monkeypatch, lambda **query: SimpleNamespace(
        get_logs=lambda **read: SimpleNamespace(next_cursor=None, rows=lines)))
    item = TableUpdateRun.model_construct(uid=run.uid)
    first = item.get_logs(limit=2)
    assert len(first.rows) == 2 and platform_logs.is_platform_cursor(first.next_cursor)
    last = item.get_logs(limit=2, cursor=first.next_cursor)
    assert len(last.rows) == 1 and last.next_cursor is None
    assert [row.uid for row in first.rows + last.rows] == [f"{run.uid}:{index}" for index in range(3)]
    # The continuation asked neither the API nor the platform again.
    assert len(asked) == 1
    with pytest.raises(ValueError, match="different query"):
        item.get_logs(limit=2, level="error", cursor=first.next_cursor)
    with pytest.raises(ValueError, match="limit"):
        item.get_logs(limit=0, cursor=first.next_cursor)
    with monkeypatch.context() as clock:
        clock.setattr(platform_logs, "monotonic", lambda: 10**20)
        with pytest.raises(platform_logs.LogCursorExpired):
            item.get_logs(limit=2, cursor=first.next_cursor)


def test_a_job_run_is_asked_for_once_and_reads_stop_at_the_page_budget(monkeypatch):
    from mainsequence.client.utils import DoesNotExist

    from metatables.client import platform_logs
    from metatables.contracts.log import LogPage

    now = datetime.now(timezone.utc)
    runs = [str(uuid4()) for _ in range(3)]
    shared, own = str(uuid4()), str(uuid4())
    page = LogPage(rows=[], next_cursor=None, availability="platform", truncated=False,
                   run_statuses=dict.fromkeys(runs, "platform"),
                   job_run_uids={runs[0]: shared, runs[1]: shared, runs[2]: own},
                   start_time=(now - timedelta(days=1)).isoformat(), end_time=now.isoformat())

    # Two attempts in one Job run the caller may not read cost one refused read.
    def refuse_shared(**query):
        if query["uid"] == shared:
            raise DoesNotExist("JobRun matching query does not exist.")
        return SimpleNamespace(get_logs=lambda **read: SimpleNamespace(next_cursor=None, rows=[
            hosted_line(read["operation_uid"], "hosted.produced")]))

    asked = platform(monkeypatch, refuse_shared)
    result = platform_logs.read_platform_logs("scope", page, {})
    assert [query["uid"] for query in asked] == [shared, own]
    assert result.run_statuses == {runs[0]: "access_required", runs[1]: "access_required", runs[2]: "available"}
    assert result.availability == "partial" and [row.run_uid for row in result.rows] == [runs[2]]

    # A Job run that never stops paging is cut at the budget and reported truncated.
    reads = []

    def endless(**read):
        reads.append(read)
        return SimpleNamespace(next_cursor="more", rows=[hosted_line(read["operation_uid"], "hosted.produced")])

    platform(monkeypatch, lambda **query: SimpleNamespace(get_logs=endless))
    result = platform_logs.read_platform_logs("scope", page, {})
    assert len(reads) == platform_logs.MAX_PLATFORM_PAGES and result.truncated


def test_snapshot_lifetime_runtime_binding_and_missing_capture(log_app, monkeypatch):
    from metatables.api.backend.integrations import run_logs

    f = log_app
    run = start(f)
    emit(f, run)
    url = f"/table-update-runs/{run.uid}/logs/"
    page = f.http.get(url, params={"limit": 1}).json()
    with monkeypatch.context() as clock:
        clock.setattr(run_logs, "monotonic", lambda: 10**20)
        assert (
            f.http.get(url, params={"limit": 1, "cursor": page["next_cursor"]}).status_code == 410
        )
    page = f.http.get(url, params={"limit": 1}).json()
    f.http.app.state.runtime = replace(
        f.state, binding=replace(f.state.binding, source_uid=uuid4())
    )
    assert f.http.get(url, params={"limit": 1, "cursor": page["next_cursor"]}).status_code == 422
    f.http.app.state.runtime = f.state
    with f.state.bootstrap.factory() as session:
        stored = session.get(UpdateRun, UUID(run.uid))
        stored.log_capture = None
        session.commit()
    result = f.http.get(url).json()
    assert result["availability"] == "unavailable" and result["rows"] == []


# The span fields of one client call (ADR 0033), as its line carries them.
SPAN = {
    "parent_span_id": "a1b2c3d4e5f60718", "http_method": "POST", "route": "/meta-tables/filter/",
    "outcome": "success", "dependency_type": "release", "dependency_name": "metatables",
    "status_code": 200, "duration_ms": 4233.83,
}
FAILED_SPAN = {**SPAN, "status_code": None, "outcome": "failed"}
NO_SPAN = dict.fromkeys(SPAN)


def span_fields(row):
    return {name: row[name] for name in SPAN}


def test_a_span_line_keeps_its_span_fields_through_the_local_reader(log_app):
    """MetaTables #174: the row's context list used to drop all of them."""
    f = log_app
    run = start(f)
    with run_log_context(
        run, update_uid=f.update_uid, output_table_uid=f.table_uid, update_hash="logs",
        execution_uid="execution",
    ):
        logger.info("dependency.call.completed", **SPAN)
        logger.warning("dependency.call.failed", **FAILED_SPAN)
        logger.info("example.produced")
    response = f.http.get(f"/table-update-runs/{run.uid}/logs/")
    assert response.status_code == 200, response.text
    rows = {row["event"]: row for row in response.json()["rows"]}
    assert span_fields(rows["dependency.call.completed"]) == SPAN
    assert span_fields(rows["dependency.call.failed"]) == FAILED_SPAN
    # A line that is not a span returns them as null.
    assert span_fields(rows["example.produced"]) == NO_SPAN
    assert rows["dependency.call.completed"]["context"]["operation_uid"] == run.uid


def test_a_span_line_keeps_its_span_fields_through_the_platform_read(log_app, monkeypatch):
    f = log_app
    run = start(f)
    with f.state.bootstrap.factory() as session:
        session.get(UpdateRun, UUID(run.uid)).log_capture = {"mode": "hosted", "job_run_uid": str(uuid4())}
        session.commit()
    TableUpdateRun, _ = hosted_client(f, monkeypatch)
    lines = [
        hosted_line(run.uid, "dependency.call.completed", 3, trace_id="6bee2c743b6046fa859dde643ab22efb",
                    span_id="585612851e04dffc", **SPAN),
        hosted_line(run.uid, "dependency.call.failed", 2, **FAILED_SPAN),
        hosted_line(run.uid, "example.produced", 1),
    ]
    platform(monkeypatch, lambda **query: SimpleNamespace(
        get_logs=lambda **read: SimpleNamespace(next_cursor=None, rows=lines)))
    page = TableUpdateRun.model_construct(uid=run.uid).get_logs()
    rows = {row.event: row.model_dump() for row in page.rows}
    assert span_fields(rows["dependency.call.completed"]) == SPAN
    assert span_fields(rows["dependency.call.failed"]) == FAILED_SPAN
    assert span_fields(rows["example.produced"]) == NO_SPAN
    assert rows["dependency.call.completed"]["context"]["span_id"] == "585612851e04dffc"


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("status_code", "200", 200), ("status_code", 200.0, 200), ("status_code", 200.5, None),
        ("status_code", True, None), ("status_code", "refused", None),
        ("duration_ms", "12.5", 12.5), ("duration_ms", 7, 7.0), ("duration_ms", float("nan"), None),
        ("duration_ms", float("inf"), None), ("duration_ms", False, None),
        ("route", "", None), ("outcome", None, None), ("parent_span_id", 16, "16"),
        # The SDK writes a route template; a value that is not one is still redacted.
        ("route", "/read/?token=abc123", "/read/?token=[redacted]"),
    ],
)
def test_span_fields_are_typed_and_redacted(field, value, expected):
    from metatables.contracts.log import LogRow, log_row

    row = log_row({"timestamp": "2026-11-28T10:00:00Z", field: value}, uid="line", run_uid="run")
    assert row[field] == expected and getattr(LogRow.model_validate(row), field) == expected

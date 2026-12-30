"""The daily security check and the Admin's "Run security check now" (ADR 0023)."""

from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import metatables.api.backend.operations.security_check as operation
from metatables.api.app.bootstrap import BootstrapError, RuntimeBootstrap, check_runtime_security
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.integrations import platform_principals, security_check_job
from metatables.api.backend.persistence.models import SQLSecurityState


@pytest.fixture
def catalog(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    SQLSecurityState.__table__.create(engine)
    with Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest={"roles": {}}))
        session.commit()
    yield engine
    engine.dispose()


class Access:
    """Changes the manifest, as a repair would, and reports what callers see meanwhile."""

    def __init__(self, engine, result=0, error=None):
        self.engine, self.result, self.error = engine, result, error
        self.seen = []

    def check(self, session, *, revisions=None):
        with Session(self.engine) as other:
            self.seen.append((other.get(SQLSecurityState, 1).last_check["outcome"], revisions))
        session.get(SQLSecurityState, 1).manifest = {"roles": {}, "repaired": True}
        session.flush()
        if self.error:
            raise self.error
        return self.result


def last_check(engine):
    with Session(engine) as session:
        state = session.get(SQLSecurityState, 1)
        return state.last_check, state.manifest, state.ready


@pytest.mark.parametrize(("statements", "outcome"), [(0, "passed"), (3, "repaired"), (None, "passed")])
def test_check_is_recorded_as_running_then_with_its_outcome(catalog, statements, outcome):
    access = Access(catalog, statements)
    with Session(catalog) as session:
        record = operation.run_security_check(session, access, trigger="schedule", revisions=["0013"])
        assert session.info["sql_security_maintenance"]
    # Callers could see the check running; it never paused SQL.
    assert access.seen == [("running", ["0013"])]
    stored, manifest, ready = last_check(catalog)
    assert stored == record and ready and manifest == {"roles": {}, "repaired": True}
    assert record["trigger"] == "schedule" and record["outcome"] == outcome
    assert record["statements"] == (statements or 0)
    assert record["started_at"] <= record["finished_at"]


def test_failed_check_rolls_back_records_its_code_and_raises(catalog):
    access = Access(catalog, error=SQLExecutionError(code="sql_principal_permission_drift"))
    with Session(catalog) as session, pytest.raises(SQLExecutionError):
        operation.run_security_check(session, access, trigger="admin")
    stored, manifest, ready = last_check(catalog)
    assert manifest == {"roles": {}} and ready
    assert stored["outcome"] == "failed" and stored["trigger"] == "admin"
    assert stored["error"] == "sql_principal_permission_drift" and "finished_at" in stored


def test_failure_without_a_code_records_only_the_exception_type(catalog):
    access = Access(catalog, error=RuntimeError("private diagnostic"))
    with Session(catalog) as session, pytest.raises(RuntimeError):
        operation.run_security_check(session, access, trigger="admin")
    assert last_check(catalog)[0]["error"] == "RuntimeError"


@dataclass(frozen=True)
class Source:
    uid: object = None


@pytest.fixture
def job_runtime(monkeypatch):
    """The Job's bootstrap, with the database replaced by its observable steps."""
    calls, runtime = [], SimpleNamespace(status="ready", current=["0016_table_namespaces"], error=None)
    source = Source()
    uid = uuid4()

    @contextmanager
    def lock(engine):
        calls.append("lock")
        yield
        calls.append("unlock")

    def open_engine(self, *, create=False):
        self.backend = SimpleNamespace(catalog=SimpleNamespace(bootstrap_lock=lock), source=source)
        self.factory = lambda: _session(calls)
        return "engine"

    def inspect(self, *, validate_schema=True):
        calls.append(("inspect", validate_schema))
        self.status, self.current, self.error, self.uid = runtime.status, runtime.current, runtime.error, uid

    def run(session, access, *, trigger, revisions, namespace_owners=None, caller_deleted=None):
        assert caller_deleted is platform_principals.caller_deleted  # Only the hosted Job asks (#204).
        calls.append(("check", access.source_uid, trigger, revisions))
        return dict(outcome="passed", statements=0)

    monkeypatch.setattr(RuntimeBootstrap, "initial_candidate", lambda self: {"class_type": "timescale_db"})
    monkeypatch.setattr(RuntimeBootstrap, "configure", lambda self, *args, **kwargs: None)
    monkeypatch.setattr(RuntimeBootstrap, "open_engine", open_engine)
    monkeypatch.setattr(RuntimeBootstrap, "inspect", inspect)
    monkeypatch.setattr(RuntimeBootstrap, "close", lambda self: calls.append("close"))
    monkeypatch.setattr("metatables.api.backend.backends.registry.backend_for",
                        lambda source: SimpleNamespace(access=SimpleNamespace(source_uid=source.uid)))
    monkeypatch.setattr(operation, "run_security_check", run)
    return SimpleNamespace(calls=calls, runtime=runtime, uid=uid)


@contextmanager
def _session(calls):
    calls.append("session")
    yield "session"


def test_job_checks_under_the_bootstrap_lock_at_the_current_revisions(job_runtime):
    assert check_runtime_security("admin") == {"status": "passed", "statements": 0,
                                               "revisions": ["0016_table_namespaces"], "namespace_owners": None,
                                               "callers": None, "retired_roles": None}
    assert job_runtime.calls == ["lock", ("inspect", False), "session",
                                 ("check", job_runtime.uid, "admin", ["0016_table_namespaces"]), "unlock", "close"]


def test_job_skips_while_the_database_awaits_this_images_migrations(job_runtime):
    job_runtime.runtime.status = "migration_required"
    assert check_runtime_security() == {"status": "skipped", "reason": "migration_required"}
    assert job_runtime.calls == ["lock", ("inspect", False), "unlock", "close"]


def test_job_fails_on_any_other_unready_runtime(job_runtime):
    job_runtime.runtime.status, job_runtime.runtime.error = "incompatible", "Unsupported revision."
    with pytest.raises(BootstrapError, match="Unsupported revision"):
        check_runtime_security()
    assert ("check" not in [call[0] for call in job_runtime.calls if isinstance(call, tuple)])


def test_cli_accepts_only_known_triggers(monkeypatch):
    import typer

    from metatables.cli import app as cli
    monkeypatch.setattr("metatables.api.app.bootstrap.check_runtime_security", lambda trigger: {"trigger": trigger})
    assert cli._check_runtime_security("admin") == {"trigger": "admin"}
    with pytest.raises(typer.BadParameter):
        cli.runtime_check_security(trigger="hourly")


class Job:
    def __init__(self, image_status="ready", runs=()):
        self.uid, self.image_status, self.runs, self.started = uuid4(), image_status, list(runs), []

    def run_job(self, *, timeout, command_args):
        self.started.append(command_args)
        return {}


def platform(monkeypatch, jobs):
    from mainsequence.client import models_helpers

    lookups = []

    def jobs_named(**kwargs):
        lookups.append(kwargs["name"])
        return list(jobs)

    monkeypatch.setattr(models_helpers.Job, "filter", jobs_named)
    monkeypatch.setattr(models_helpers.JobRun, "filter",
                        lambda **kwargs: [run for job in jobs if str(job.uid) == kwargs["job__uid"] for run in job.runs])
    return lookups


def test_admin_run_starts_one_job_run_with_the_admin_trigger(monkeypatch):
    job = Job(runs=[SimpleNamespace(status="SUCCEEDED")])
    assert platform(monkeypatch, [job]) == []
    started = security_check_job.start_security_check_job()
    assert started["job_uid"] == str(job.uid) and started["requested_at"]
    assert job.started == [["--trigger", "admin"]]


@pytest.mark.parametrize(("jobs", "status", "detail"), [
    ([], 503, "no security check Job"),
    ([Job(image_status="building")], 409, "image is not ready"),
    ([Job(runs=[SimpleNamespace(status="RUNNING")])], 409, "already running"),
    ([Job(runs=[SimpleNamespace(status="pending")])], 409, "already running"),
])
def test_admin_run_refuses_without_a_ready_idle_job(monkeypatch, jobs, status, detail):
    platform(monkeypatch, jobs)
    with pytest.raises(security_check_job.SecurityCheckUnavailable) as refused:
        security_check_job.start_security_check_job()
    assert refused.value.status_code == status and detail in refused.value.detail
    assert all(not job.started for job in jobs)


def test_platform_failure_is_reported_without_its_detail(monkeypatch):
    from mainsequence.client import models_helpers

    def fail(**kwargs):
        raise RuntimeError("private platform detail")

    monkeypatch.setattr(models_helpers.Job, "filter", fail)
    with pytest.raises(security_check_job.SecurityCheckUnavailable) as refused:
        security_check_job.start_security_check_job()
    assert refused.value.status_code == 503 and "private" not in refused.value.detail


def hosted_request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        runtime=SimpleNamespace(config=SimpleNamespace(local_mode=False)))))


def test_hosted_route_starts_the_job_and_never_checks_in_the_request():
    from metatables.api.app.routes.security import run_security_check_now

    response = Response()
    result = run_security_check_now(hosted_request(), response, actor=None, session=None, sources=None,
                                    start_job=lambda: {"job_uid": "job", "requested_at": "now"})
    assert response.status_code == 202
    assert result == {"status": "started", "job_uid": "job", "requested_at": "now"}


def test_hosted_route_answers_with_the_refusal():
    from metatables.api.app.routes.security import run_security_check_now

    def refuse():
        raise security_check_job.SecurityCheckUnavailable(409, "A security check is already running.")

    with pytest.raises(HTTPException) as refused:
        run_security_check_now(hosted_request(), Response(), actor=None, session=None, sources=None,
                               start_job=refuse)
    assert refused.value.status_code == 409 and refused.value.detail == "A security check is already running."


def test_the_hosted_check_records_which_namespaces_have_no_owning_branch(catalog):
    """Report only (#182): the check reads, records and changes no binding."""
    report = {"owned": 2, "resolvable": [], "unresolved": [{"namespace": "workspaces", "reason": "workloads_without_branch"}]}
    with Session(catalog) as session:
        record = operation.run_security_check(session, Access(catalog), trigger="schedule",
                                              namespace_owners=lambda session: report)
    assert record["namespace_owners"] == report and last_check(catalog)[0]["namespace_owners"] == report

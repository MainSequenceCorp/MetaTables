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
from metatables.api.backend.integrations import security_check_job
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

    def run(session, access, *, trigger, revisions):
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
                                               "revisions": ["0016_table_namespaces"]}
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


@pytest.fixture
def directory(monkeypatch):
    """The platform as the admin who runs the check now sees it: no Teams, by default."""
    from metatables.api.app.routes import security

    seen = SimpleNamespace(teams={}, unreadable=[], users=[], workloads=[])
    monkeypatch.setattr(security, "readable_teams", lambda uids: (
        {uid: seen.teams[uid] for uid in uids if uid in seen.teams}, [uid for uid in uids if uid in seen.unreadable]))
    monkeypatch.setattr(security, "directory_candidates", lambda: (seen.users, []))
    monkeypatch.setattr(security, "granted_workload_candidates",
                        lambda uids: [user for user in seen.workloads if user["uid"] in uids])
    return seen


@pytest.fixture
def full_catalog(tmp_path):
    from metatables.api.backend.persistence.models import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'full.sqlite'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest={"roles": {}}))
        session.commit()
    yield engine
    engine.dispose()


def test_hosted_route_starts_the_job_and_never_checks_in_the_request(full_catalog, directory):
    from metatables.api.app.routes.security import run_security_check_now

    response = Response()
    with Session(full_catalog) as session:
        result = run_security_check_now(hosted_request(), response, actor=SimpleNamespace(user_uid=uuid4()),
                                        session=session, sources=None,
                                        start_job=lambda: {"job_uid": "job", "requested_at": "now"})
    assert response.status_code == 202
    assert {key: result[key] for key in ("status", "job_uid", "requested_at")} == {
        "status": "started", "job_uid": "job", "requested_at": "now"}
    assert result["team_workloads"]["status"] == "read" and result["team_workloads"]["bindings"] == []


def test_hosted_route_answers_with_the_refusal(full_catalog, directory):
    from metatables.api.app.routes.security import run_security_check_now

    def refuse():
        raise security_check_job.SecurityCheckUnavailable(409, "A security check is already running.")

    with Session(full_catalog) as session, pytest.raises(HTTPException) as refused:
        run_security_check_now(hosted_request(), Response(), actor=SimpleNamespace(user_uid=uuid4()),
                               session=session, sources=None, start_job=refuse)
    assert refused.value.status_code == 409 and refused.value.detail == "A security check is already running."


def test_an_admins_run_reports_every_team_binding_that_reaches_a_workload(full_catalog, directory):
    """The whole catalog in one read, as the admin (#182): namespaces, tables in a namespace or in
    none, and no table limit. It changes no binding."""
    from metatables.api.app.routes.security import run_security_check_now
    from metatables.api.backend.domain.catalog_rules import TableRegistration
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.grants import GrantRepository
    from metatables.api.backend.persistence.models import MetaTableGrant, NamespaceGrant

    ops, people, hidden = uuid4(), uuid4(), uuid4()
    job, person, stranger = str(uuid4()), str(uuid4()), str(uuid4())
    directory.teams = {ops: {"name": "ops", "members": {job, person, stranger}},
                       people: {"name": "people", "members": {person}}}
    directory.unreadable = [hidden]
    directory.users = [{"uid": person, "name": "Ana", "identity_type": "person"}]
    directory.workloads = [{"uid": job, "name": "migrate (Job workload)", "identity_type": "workload"}]
    with Session(full_catalog) as session:
        repo, grants = CatalogRepository(session), GrantRepository(session)
        ledger, _ = repo.get_or_create_namespace(name="ledger")
        loose = repo.register_table(TableRegistration(
            data_source_uid=uuid4(), physical_table_name="loose", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active"))
        for team, role in ((ops, "editor"), (people, "data_viewer"), (hidden, "data_viewer")):
            grants.set_namespace_grant(namespace_uid=ledger.uid, principal_kind="team", principal_uid=team, role=role)
        grants.set_table_grant(table_uid=loose.uid, principal_kind="team", principal_uid=ops, role="data_writer")
        session.commit()
        before = sorted((g.principal_uid, g.access_level) for model in (NamespaceGrant, MetaTableGrant)
                        for g in session.query(model))
        result = run_security_check_now(hosted_request(), Response(), actor=SimpleNamespace(user_uid=uuid4()),
                                        session=session, sources=None,
                                        start_job=lambda: {"job_uid": "job", "requested_at": "now"})
        after = sorted((g.principal_uid, g.access_level) for model in (NamespaceGrant, MetaTableGrant)
                       for g in session.query(model))
    report = result["team_workloads"]
    assert {(b["target_kind"], b["target_name"], b["team_name"], b["role"], tuple(w["uid"] for w in b["workloads"]))
            for b in report["bindings"]} == {("namespace", "ledger", "ops", "editor", (job,)),
                                             ("table", "loose", "ops", "data_writer", (job,))}
    assert report["team_bindings"] == 4
    assert report["unread_team_uids"] == [str(hidden)]
    assert report["unidentified_user_uids"] == [stranger]
    assert before == after
    # The Job's run keeps the report on its record.
    with Session(full_catalog) as session:
        assert session.get(SQLSecurityState, 1).last_check["team_workloads"] == report
        record = operation.run_security_check(session, Access(full_catalog), trigger="admin")
    assert record["team_workloads"] == report


def test_a_scheduled_run_says_it_read_no_team_members(catalog):
    with Session(catalog) as session:
        operation.record_team_workloads(session, {"status": "read", "bindings": []})
        record = operation.run_security_check(session, Access(catalog), trigger="schedule")
    assert record["team_workloads"] == operation.TEAM_MEMBERS_NOT_READ
    assert last_check(catalog)[0]["team_workloads"]["status"] == "not_read"

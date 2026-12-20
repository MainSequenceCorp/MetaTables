"""`metatables runtime upgrade`: the deployment gate for the declared runtime database."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.script import ScriptDirectory

import metatables.api.app.bootstrap as bootstrap
from metatables.api.app.bootstrap import BootstrapError, RuntimeBootstrap, deploy_runtime_database
from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION
from metatables.api.backend.persistence.database import migration_config
from metatables.cli import app as cli
from tests.auth.test_runtime_bootstrap import bootstrap_client

# The system migration heads this package ships; a new revision changes them, not the tests.
CATALOG_HEADS = sorted(ScriptDirectory.from_config(migration_config()).get_heads())

USER = uuid4()
SOURCE = uuid4()
CANDIDATE = {"display_name": "development", "class_type": "timescale_db", "configuration": {"host": "db"}}


@pytest.fixture
def gate(monkeypatch):
    calls = []

    def declared(self):
        calls.append(("declared", self.config.configuration_path, self.config.local_mode))
        return CANDIDATE

    def configure(self, candidate, owner, *, validate_schema=True, inspect_database=True):
        calls.append(("configure", candidate, owner, validate_schema, inspect_database))
        self.current, self.status = list(revisions["before"]), "ready" if revisions["before"] else "migration_required"

    def migrate(self, user_uid):
        calls.append(("migrate", user_uid))
        self.current, self.uid, self.status = list(revisions["after"]), SOURCE, "ready"
        return list(revisions["before"])

    revisions = {"before": ["0009"], "after": ["0009"]}
    monkeypatch.setattr(RuntimeBootstrap, "initial_candidate", declared)
    monkeypatch.setattr(RuntimeBootstrap, "configure", configure)
    monkeypatch.setattr(RuntimeBootstrap, "migrate", migrate)
    monkeypatch.setattr(RuntimeBootstrap, "close", lambda self: calls.append(("close",)))
    return SimpleNamespace(calls=calls, revisions=revisions)


def test_every_deployment_verifies_migrates_and_registers(gate):
    # Even an up-to-date database is freshly checked, so a changed declaration
    # or a rotated password is applied by this deployment.
    assert deploy_runtime_database(USER) == {"status": "up_to_date", "previous_revisions": ["0009"],
                                             "revisions": ["0009"], "data_source_uid": str(SOURCE),
                                             "namespace_owners": None}
    assert gate.calls == [("declared", DEPLOYMENT_CONFIGURATION, False), ("configure", CANDIDATE, USER, False, False),
                          ("migrate", USER), ("close",)]


@pytest.mark.parametrize(("before", "after", "status"), [([], ["0009"], "initialized"),
                                                          (["0008"], ["0009"], "upgraded")])
def test_first_deployment_initializes_and_later_ones_upgrade(gate, before, after, status):
    gate.revisions.update(before=before, after=after)
    result = deploy_runtime_database(USER)
    assert result["status"] == status and result["previous_revisions"] == before and result["revisions"] == after


def test_missing_declaration_fails_the_deployment_before_any_ddl(monkeypatch):
    def undeclared(self):
        self.error = "This deployment declares no runtime database."
    monkeypatch.setattr(RuntimeBootstrap, "initial_candidate", undeclared)
    monkeypatch.setattr(RuntimeBootstrap, "migrate", lambda *_: pytest.fail("the gate must not touch the database"))
    with pytest.raises(BootstrapError, match="declares no runtime database"):
        deploy_runtime_database(USER)


def test_job_registers_the_runtime_as_its_sdk_user(monkeypatch):
    monkeypatch.setattr("metatables.api.app.runtime.resolve_sdk_user_identity", lambda: SimpleNamespace(user_uid=USER))
    monkeypatch.setattr(bootstrap, "deploy_runtime_database", lambda user_uid: {"status": "up_to_date", "user": user_uid})
    assert cli._upgrade_runtime() == {"status": "up_to_date", "user": USER}


@pytest.fixture
def sqlite_gate(bootstrap_client, monkeypatch):
    """Exercise the deployment gate's real migration path on an isolated SQLite runtime."""
    client, _, _ = bootstrap_client
    target = client.app.state.runtime.bootstrap
    candidate = target.candidate
    monkeypatch.setattr(bootstrap, "RuntimeBootstrap", lambda *args: target)
    monkeypatch.setattr(target, "initial_candidate", lambda: candidate)
    return target


@pytest.mark.parametrize("state", ["fresh", "current", "pending"])
def test_deployment_validates_schema_once_under_lock_and_reapplies_access(sqlite_gate, monkeypatch, state):
    from alembic import command

    from metatables.api.backend.backends.catalog import SQLiteCatalog
    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    from metatables.api.backend.operations import catalog_schema
    from metatables.api.backend.persistence.database import (
        catalog_migration_connection,
        migration_config,
    )

    target = sqlite_gate
    if state != "fresh":
        target.migrate(USER)
    if state == "pending":
        with catalog_migration_connection(target.engine) as connection:
            config = migration_config()
            config.attributes["connection"] = connection
            command.downgrade(config, "0011_table_search")

    locked = False
    checks, access_updates = [], []
    original_lock = SQLiteCatalog.bootstrap_lock
    original_validate = catalog_schema.validate_system_schema
    original_initialize = SQLiteAccess.initialize

    @contextmanager
    def lock(catalog, engine):
        nonlocal locked
        with original_lock(catalog, engine) as held:
            locked = True
            try:
                yield held
                # Registration is verified before the validation's lock expires.
                assert target.status == "ready"
            finally:
                locked = False

    def validate(connection, catalog):
        assert locked
        checks.append(connection)
        return original_validate(connection, catalog)

    def initialize(access, session, **kwargs):
        assert locked and len(checks) == 1
        access_updates.append(kwargs["revisions"])
        return original_initialize(access, session, **kwargs)

    monkeypatch.setattr(SQLiteCatalog, "bootstrap_lock", lock)
    monkeypatch.setattr(catalog_schema, "validate_system_schema", validate)
    monkeypatch.setattr(SQLiteAccess, "initialize", initialize)
    result = deploy_runtime_database(USER)
    assert result["status"] == {"fresh": "initialized", "current": "up_to_date", "pending": "upgraded"}[state]
    assert result["revisions"] == CATALOG_HEADS
    assert len(checks) == len(access_updates) == 1
    # Access setup learns the system migration heads it runs at (ADR 0023).
    assert access_updates == [CATALOG_HEADS]


@pytest.mark.parametrize(("damage", "error"), [
    ("DROP TABLE grant_audit", "catalog_required_table_missing"),
    ("DROP INDEX uq_source_runtime", "catalog_unique_constraint_or_index_missing"),
])
def test_current_deployment_rejects_schema_drift_before_access_setup(sqlite_gate, monkeypatch, damage, error):
    from metatables.api.backend.backends.sqlite_access import SQLiteAccess

    target = sqlite_gate
    target.migrate(USER)
    with target.engine.begin() as connection:
        connection.exec_driver_sql(damage)
    monkeypatch.setattr(SQLiteAccess, "initialize", lambda *args: pytest.fail("Schema drift must block access setup"))
    with pytest.raises(BootstrapError):
        deploy_runtime_database(USER)
    assert target.status == "incompatible" and target.error == error


def test_unchanged_deployment_has_no_catalog_or_journal_writes(sqlite_gate, monkeypatch, caplog):
    from copy import deepcopy

    from sqlalchemy import Engine, event

    from metatables.api.backend.operations.bootstrap_migrations import read_progress

    target = sqlite_gate
    assert deploy_runtime_database(USER)["status"] == "initialized"
    with target.engine.connect() as connection:
        before = deepcopy(read_progress(connection))
    changes = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if connection.engine.url.database == target.engine.url.database and statement.lstrip().upper().startswith(
            ("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")
        ):
            changes.append(statement)

    monkeypatch.setattr("alembic.command.upgrade", lambda *args: pytest.fail("Current heads must not invoke Alembic"))
    event.listen(Engine, "before_cursor_execute", record)
    try:
        with caplog.at_level("INFO", logger="metatables.bootstrap"):
            for _ in range(2):
                assert deploy_runtime_database(USER)["status"] == "up_to_date"
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    with target.engine.connect() as connection:
        assert read_progress(connection) == before
    assert changes == []
    for phase in ("lock_wait", "locked_preflight", "system_schema_validation", "security_reconciliation",
                  "credential_store", "registration_commit", "registration_verification", "deployment_migration"):
        assert f"Bootstrap phase {phase} took" in caplog.text


def test_hosted_migration_inspects_once_under_lock_and_rechecks_registration(sqlite_gate, monkeypatch):
    from dataclasses import replace

    from metatables.api.backend.backends.catalog import SQLiteCatalog

    target = sqlite_gate
    target.migrate(USER)
    # Exercise the hosted control flow on the already configured disposable
    # database, without provisioning or connecting to any hosted server.
    target.config = replace(target.config, local_mode=False)
    inside = False
    checks, registrations = [], []
    original_lock = SQLiteCatalog.bootstrap_lock
    original_inspect, original_registration = target.inspect, target.inspect_registration

    @contextmanager
    def lock(catalog, engine):
        nonlocal inside
        with original_lock(catalog, engine) as held:
            inside = True
            try:
                yield held
            finally:
                inside = False

    def inspect(**kwargs):
        assert inside
        checks.append(1)
        return original_inspect(**kwargs)

    def registration():
        assert inside
        registrations.append(1)
        return original_registration()

    monkeypatch.setattr(SQLiteCatalog, "bootstrap_lock", lock)
    monkeypatch.setattr(target, "inspect", inspect)
    monkeypatch.setattr(target, "inspect_registration", registration)
    assert target.migrate(USER) == CATALOG_HEADS
    assert len(checks) == 1 and len(registrations) == 2


@pytest.mark.parametrize("damage", ["interrupted", "unknown_outcome", "changed_plan", "missing_journal"])
def test_current_heads_keep_bootstrap_recovery(sqlite_gate, damage):
    from metatables.api.backend.operations.bootstrap_migrations import progress, read_progress

    target = sqlite_gate
    target.migrate(USER)
    with target.engine.begin() as connection:
        record = read_progress(connection)
        record["status"] = "running"
        if damage == "missing_journal":
            connection.execute(progress.delete())
        else:
            if damage == "unknown_outcome":
                record["steps"] = {"lost": {"status": "intent"}}
            elif damage == "changed_plan":
                record["plan"] = "different"
            connection.execute(progress.update().values(record=record))
    if damage in {"unknown_outcome", "changed_plan"}:
        with pytest.raises(BootstrapError, match="repair_required"):
            deploy_runtime_database(USER)
        with target.engine.connect() as connection:
            assert read_progress(connection) == record
    else:
        assert deploy_runtime_database(USER)["status"] == "up_to_date"
        with target.engine.connect() as connection:
            assert read_progress(connection)["status"] == "complete"
        assert deploy_runtime_database(USER)["status"] == "up_to_date"

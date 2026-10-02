"""A DataSource keeps its registration identity when its catalog is initialized."""
from contextlib import nullcontext
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.app.bootstrap import RuntimeBootstrap
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.app.runtime_control import write_state
from metatables.api.app.source_registrations import read_registry, reconcile_runtime
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import DataSource


def test_hosted_bootstrap_preserves_registered_datasource_uid(tmp_path, monkeypatch):
    configuration = tmp_path / "configuration.yaml"
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=configuration), None)
    uid, user = uuid4(), uuid4()
    bootstrap.selected_source_uid = str(uid)
    bootstrap.candidate = dict(display_name="Hosted", class_type="postgresql", configuration={
        "host": "db.example.invalid", "database_name": "tables", "database_user": "tables"})
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    upgrade_catalog(engine)
    bootstrap.engine = engine
    bootstrap.factory = sessionmaker(engine, expire_on_commit=False)

    @dataclass
    class Source:
        uid: UUID | None = None

    bootstrap.backend = SimpleNamespace(source=Source())
    # Keep the actual migration/registration transaction; isolate hosted driver
    # and schema-access setup, which the engine contract tests cover separately.
    monkeypatch.setattr(bootstrap, "migration_lock", nullcontext)
    monkeypatch.setattr("metatables.api.backend.backends.registry.backend_for", lambda source:
        SimpleNamespace(access=SimpleNamespace(initialize=lambda session: None)))

    def inspect_registration():
        with bootstrap.factory() as session:
            row = session.scalar(select(DataSource).where(DataSource.is_runtime.is_(True)))
            bootstrap.status = "ready" if row else "registration_required"
            bootstrap.uid = row.uid if row else None
    monkeypatch.setattr(bootstrap, "inspect", inspect_registration)
    try:
        bootstrap.migrate(user)
        with bootstrap.factory() as session:
            rows = session.scalars(select(DataSource)).all()
            assert len(rows) == 1
            assert rows[0].uid == uid
            assert rows[0].is_runtime and rows[0].is_default
        assert bootstrap.uid == uid
        bootstrap.migrate(user)
        with bootstrap.factory() as session:
            assert session.scalar(select(DataSource.uid)) == uid
    finally:
        bootstrap.close()


def test_legacy_runtime_alias_is_reconciled_without_losing_other_sources(tmp_path):
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False,
        configuration_path=tmp_path / "configuration.yaml"), None)
    alias, canonical, other = uuid4(), uuid4(), uuid4()
    config = {"host": "db.example.invalid", "database_name": "tables", "database_user": "tables"}
    bootstrap.candidate = dict(display_name="Hosted", class_type="postgresql", configuration=config)
    bootstrap.selected_source_uid = str(alias)
    from datetime import datetime, timezone
    row = DataSource(uid=canonical, display_name="Hosted", class_type="postgresql", configuration=config,
        status="AVAILABLE", storage_access_mode="read_write", created_at=datetime.now(timezone.utc))
    path = bootstrap.saved_path.with_name("runtime-source-candidates.json")
    path.parent.mkdir(parents=True)
    original = {"uid": str(alias), **bootstrap.candidate}
    untouched = {"uid": str(other), "display_name": "Another source"}
    write_state(path, {str(alias): original, str(other): untouched})
    reconcile_runtime(bootstrap, row, persist=False)
    saved = read_registry(path)
    assert set(saved) == {str(canonical), str(other)}
    assert saved[str(other)] == untouched
    assert saved[str(canonical)]["configuration"] == config
    assert bootstrap.selected_source_uid == str(canonical)
    restarted = RuntimeBootstrap(bootstrap.config, None)
    assert restarted.initial_candidate() == bootstrap.candidate
    assert restarted.selected_source_uid == str(canonical)


def test_setup_reports_the_database_privilege_error_without_sql_or_parameters(tmp_path, monkeypatch):
    import pytest
    from sqlalchemy.exc import ProgrammingError

    from metatables.api.app.bootstrap import BootstrapError

    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False,
        configuration_path=tmp_path / "configuration.yaml"), None)
    bootstrap.selected_source_uid = str(uuid4())
    bootstrap.candidate = dict(display_name="Hosted", class_type="timescale_db", configuration={
        "host": "db.example.invalid", "database_name": "tables", "database_user": "tables"})
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    bootstrap.engine = engine
    bootstrap.factory = sessionmaker(engine, expire_on_commit=False)

    @dataclass
    class Source:
        uid: UUID | None = None

    bootstrap.backend = SimpleNamespace(source=Source())
    monkeypatch.setattr(bootstrap, "migration_lock", nullcontext)
    monkeypatch.setattr(bootstrap, "inspect", lambda: setattr(bootstrap, "status", "registration_required"))
    # A TimescaleDB runtime whose extension objects belong to the superuser.
    denied = SimpleNamespace(pgcode="42501", diag=SimpleNamespace(message_primary="permission denied for table job_errors"))

    def initialize(session):
        raise ProgrammingError('REVOKE ALL ON ALL TABLES IN SCHEMA "_timescaledb_internal" FROM PUBLIC',
                               {"password": "do-not-show"}, denied)

    monkeypatch.setattr("metatables.api.backend.backends.registry.backend_for", lambda source:
        SimpleNamespace(access=SimpleNamespace(initialize=initialize)))
    try:
        with pytest.raises(BootstrapError) as raised:
            bootstrap.migrate(uuid4())
    finally:
        bootstrap.close()
    message = str(raised.value)
    assert "permission denied for table job_errors" in message
    assert "must own the runtime database" in message
    assert "REVOKE" not in message and "do-not-show" not in message
    assert bootstrap.error == message


def _fresh_hosted_bootstrap(tmp_path, problems):
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False,
        configuration_path=tmp_path / "configuration.yaml"), None)
    bootstrap.candidate = dict(display_name="Development", class_type="timescale_db", configuration={
        "host": "db.example.invalid", "database_name": "development", "database_user": "metatables_dev"})
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    bootstrap.engine = engine
    bootstrap.factory = sessionmaker(engine, expire_on_commit=False)
    bootstrap.backend = SimpleNamespace(access=SimpleNamespace(prerequisite_problems=lambda connection: problems))
    return bootstrap


def test_unsecurable_database_is_blocked_before_any_setup_ddl(tmp_path, monkeypatch):
    import pytest

    from metatables.api.app.bootstrap import BootstrapError

    bootstrap = _fresh_hosted_bootstrap(tmp_path, [
        'metatables_dev does not own database "development"',
        "312 object(s) are owned by postgres (extension timescaledb), e.g. schema _timescaledb_internal",
    ])
    monkeypatch.setattr("metatables.api.app.bootstrap.upgrade_catalog",
                        lambda engine: pytest.fail("Setup DDL ran on a database the login cannot secure"))
    try:
        bootstrap.inspect()
        assert bootstrap.status == "incompatible"
        assert 'metatables_dev does not own database "development"' in bootstrap.error
        assert "extension timescaledb" in bootstrap.error
        with pytest.raises(BootstrapError, match="cannot secure this database"):
            bootstrap.migrate(uuid4())
    finally:
        bootstrap.close()


def test_securable_fresh_database_still_requires_migrations(tmp_path):
    bootstrap = _fresh_hosted_bootstrap(tmp_path, [])
    try:
        bootstrap.inspect()
        assert bootstrap.status == "migration_required" and bootstrap.error is None
    finally:
        bootstrap.close()


def test_postgresql_prerequisites_name_only_what_metatables_needs():
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    def check(row, schema="public"):
        access = PostgreSQLAccess.__new__(PostgreSQLAccess)
        access.source = SimpleNamespace(connection=SimpleNamespace(default_schema=schema))
        connection = SimpleNamespace(execute=lambda *args: SimpleNamespace(one=lambda: row))
        return access.prerequisite_problems(connection)

    # A shared database qualifies: the login need not own it or anyone else's objects.
    assert check(("metatables_dev", "development", True, True, None, True)) == []
    assert check(("app", "shared", False, False, None, False), schema="tables") == [
        "app lacks CREATEROLE",
        'app cannot create schemas in database "shared"',
        'app cannot create tables in schema "tables"',
    ]
    assert check(("app", "shared", True, False, "someone", True)) == ['schema "metatables" belongs to someone']

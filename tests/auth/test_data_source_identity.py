"""A DataSource keeps its registration identity when its catalog is initialized."""
from contextlib import nullcontext
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.app.bootstrap import RuntimeBootstrap
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.backends.catalog import HeldLock
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import DataSource


def test_deployment_registers_the_declared_runtime_and_follows_its_declaration(tmp_path, monkeypatch):
    configuration = tmp_path / "configuration.yaml"
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=configuration), None)
    user = uuid4()
    bootstrap.candidate = dict(display_name="tables", class_type="postgresql", configuration={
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
    monkeypatch.setattr(bootstrap, "migration_lock", lambda: nullcontext(HeldLock()))
    monkeypatch.setattr("metatables.api.backend.backends.registry.backend_for", lambda source:
        SimpleNamespace(access=SimpleNamespace(initialize=lambda session, revisions: None)))

    def inspect_registration(*, validate_schema=True):
        with bootstrap.factory() as session:
            row = session.scalar(select(DataSource).where(DataSource.is_runtime.is_(True)))
            bootstrap.status = "ready" if row and bootstrap.matches(row) else "registration_required"
            bootstrap.uid = row.uid if row else None
    monkeypatch.setattr(bootstrap, "inspect", inspect_registration)
    try:
        bootstrap.migrate(user)
        uid = bootstrap.uid
        with bootstrap.factory() as session:
            rows = session.scalars(select(DataSource)).all()
            assert [row.uid for row in rows] == [uid]
            assert rows[0].is_runtime and rows[0].is_default and rows[0].created_by_user_uid == user
        # The same database reached through a new address: the deployment
        # updates the registration instead of refusing or creating another.
        bootstrap.candidate = dict(bootstrap.candidate, configuration=dict(
            bootstrap.candidate["configuration"], host="tunnel.example.invalid"))
        bootstrap.migrate(uuid4())
        with bootstrap.factory() as session:
            row = session.scalar(select(DataSource))
            assert row.uid == uid and row.configuration["host"] == "tunnel.example.invalid"
            assert row.created_by_user_uid == user
        assert bootstrap.status == "ready"
    finally:
        bootstrap.close()


def test_setup_reports_the_database_privilege_error_without_sql_or_parameters(tmp_path, monkeypatch):
    import pytest
    from sqlalchemy.exc import ProgrammingError

    from metatables.api.app.bootstrap import BootstrapError

    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False,
        configuration_path=tmp_path / "configuration.yaml"), None)
    bootstrap.candidate = dict(display_name="Hosted", class_type="timescale_db", configuration={
        "host": "db.example.invalid", "database_name": "tables", "database_user": "tables"})
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    bootstrap.engine = engine
    bootstrap.factory = sessionmaker(engine, expire_on_commit=False)

    @dataclass
    class Source:
        uid: UUID | None = None

    bootstrap.backend = SimpleNamespace(source=Source())
    monkeypatch.setattr(bootstrap, "migration_lock", lambda: nullcontext(HeldLock()))
    monkeypatch.setattr(bootstrap, "inspect", lambda **_: setattr(bootstrap, "status", "registration_required"))
    # A TimescaleDB runtime whose extension objects belong to the superuser.
    denied = SimpleNamespace(pgcode="42501", diag=SimpleNamespace(message_primary="permission denied for table job_errors"))

    def initialize(session, revisions):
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
    # Hosted prerequisite inspection now runs after taking the read-only
    # bootstrap lock; isolate that lock along with this fixture's hosted adapter.
    monkeypatch.setattr(bootstrap, "migration_lock", lambda: nullcontext(HeldLock()))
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


@pytest.mark.parametrize("grants, problems", [
    (["GRANT SELECT, INSERT, CREATE, DROP ON *.* TO `app`@`%` WITH GRANT OPTION",
      "GRANT ROLE_ADMIN ON *.* TO `app`@`%`"], []),
    (["GRANT USAGE ON *.* TO `app`@`%`", "GRANT ALL PRIVILEGES ON `%`.* TO `app`@`%` WITH GRANT OPTION"], []),
    # What sufficed while every table was in the one runtime database.
    (["GRANT CREATE USER ON *.* TO `app`@`%`", "GRANT ALL PRIVILEGES ON `my\\_app`.* TO `app`@`%` WITH GRANT OPTION"],
     ["app@% cannot create databases (CREATE on *.*)",
      "app@% cannot grant access to the databases it creates (GRANT OPTION on *.*)"]),
    (["GRANT CREATE ON *.* TO `app`@`%`"],
     ["app@% cannot grant access to the databases it creates (GRANT OPTION on *.*)"]),
], ids=["every-database", "every-name", "one-database", "no-grant-option"])
def test_mysql_prerequisites_cover_the_databases_of_namespaces(grants, problems):
    from metatables.api.backend.backends.hosted_access import MySQLAccess

    connection = SimpleNamespace(exec_driver_sql=lambda sql: SimpleNamespace(
        scalar=lambda: "app@%", all=lambda: [(grant,) for grant in grants]))
    assert MySQLAccess.__new__(MySQLAccess).prerequisite_problems(connection) == problems


@pytest.mark.parametrize("tables, database", [
    ({("ledger", "account")}, None),
    ({("ledger", "account"), ("runtime", "note")}, "runtime"),
    ({("public", "note")}, "runtime"),
    (set(), None),
], ids=["only-namespaces", "both", "default", "nothing"])
def test_a_mysql_caller_selects_the_runtime_database_only_with_a_table_in_it(tables, database):
    from metatables.api.backend.backends.access import ExecutionIdentity
    from metatables.api.backend.backends.hosted_access import MySQLAccess
    from metatables.api.backend.integrations.runtime_data_sources import ConnectionSettings

    access = MySQLAccess.__new__(MySQLAccess)
    access.source = SimpleNamespace(connection=ConnectionSettings(
        "127.0.0.1", 3306, "runtime", "app", "x", "disable", "runtime", "utf8mb4", None, None, None, None))
    settings = access.caller_settings(ExecutionIdentity(uuid4(), "mt_role", "y", frozenset(tables), frozenset()))
    assert (settings.database_name, settings.database_user) == (database, "mt_role")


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

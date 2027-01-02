"""Real engine fixtures; a requested engine must connect, never skip."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from metatables.api.backend.persistence.database import create_catalog_engine


@pytest.fixture(scope="session")
def engine_kind():
    return os.environ.get("METATABLES_TEST_ENGINE", "sqlite")


@pytest.fixture
def engine(engine_kind, tmp_path):
    if engine_kind == "sqlite":
        target = create_catalog_engine(f"sqlite:///{tmp_path}/runtime.sqlite", allow_sqlite=True)
    else:
        urls = {
            "postgresql": "postgresql+psycopg2://metatables_test:test-only-postgres@postgresql/metatables_test",
            "timescale_db": "postgresql+psycopg2://metatables_test:test-only-timescale@timescale/metatables_test",
            "mysql": "mysql+pymysql://root:test-only-mysql-root@mysql/metatables_test",
            "mssql": "mssql+pyodbc://sa:Test-Only-SqlServer-482!@mssql/master?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes",
        }
        base = sa.create_engine(urls[engine_kind], isolation_level="AUTOCOMMIT")
        database = "test_" + uuid4().hex[:16]
        with base.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {database}")
        target = create_catalog_engine(base.url.set(database=database))
    try:
        yield target
    finally:
        target.dispose()
        if engine_kind != "sqlite":
            from metatables.api.backend.backends.connection_pool import close_all
            # Reused login connections would keep the database in use (ADR 0022).
            close_all()
            with base.connect() as connection:
                if engine_kind == "mysql" and sa.inspect(connection).has_table("namespace", schema=database):
                    # A namespace is a database there, and the next test uses the same names (ADR 0042).
                    # Keys between them would otherwise decide the order in which they can go.
                    connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
                    for name in connection.exec_driver_sql(
                            f"SELECT name FROM {database}.namespace WHERE container IN ('creating', 'managed')"
                    ).scalars().all():
                        connection.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
                if engine_kind == "mssql":
                    connection.exec_driver_sql(
                        f"ALTER DATABASE {database} SET SINGLE_USER WITH ROLLBACK IMMEDIATE"
                    )
                connection.exec_driver_sql(f"DROP DATABASE {database}")
            base.dispose()


def pytest_sessionfinish(session, exitstatus):
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    # This hook also runs when pytest collects the entire repository. Only
    # required matrix skips fail the gate, not optional tests elsewhere.
    if reporter and any(
        (session.config.rootpath / report.nodeid.split("::", 1)[0])
        .resolve()
        .is_relative_to(Path(__file__).parent)
        for report in reporter.stats.get("skipped", ())
    ):
        session.exitstatus = 1


@pytest.fixture
def source(engine, engine_kind):
    from pathlib import Path

    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        MSSQLConnectionSettings,
        RuntimeDataSource,
        SQLiteConnectionSettings,
    )

    url = engine.url
    schema = (
        url.database if engine_kind == "mysql" else "dbo" if engine_kind == "mssql" else "public"
    )
    if engine_kind == "sqlite":
        settings = SQLiteConnectionSettings(Path(url.database))
    elif engine_kind == "mssql":
        settings = MSSQLConnectionSettings(
            host=url.host,
            port=url.port or 1433,
            database_name=url.database,
            database_user=url.username,
            password=url.password,
            default_schema=schema,
            trust_server_certificate=True,
        )
    else:
        settings = ConnectionSettings(
            host=url.host,
            port=url.port or (3306 if engine_kind == "mysql" else 5432),
            database_name=url.database,
            database_user=url.username,
            password=url.password,
            ssl_mode="disable",
            default_schema=schema,
            default_charset="utf8mb4",
            connection_timezone="UTC",
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        )
    uid = uuid4()
    return RuntimeDataSource(
        uid=uid,
        class_type=engine_kind,
        status="AVAILABLE",
        connection=settings,
        storage_access_mode='read_write',
    )


@pytest.fixture
def backend(source):
    from metatables.api.backend.backends.registry import backend_for

    return backend_for(source)


@pytest.fixture
def physical_table(engine, source, backend):
    from metatables.api.backend.persistence.database import catalog_migration_connection

    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    metadata = sa.MetaData()
    # This is the migration-owned path used by all engines, with real DDL.
    table = sa.Table(
        "observations",
        metadata,
        sa.Column("at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("symbol", sa.String(32), primary_key=True),
        sa.Column("value", sa.Float),
        schema=schema,
    )
    with catalog_migration_connection(engine) as connection:
        table.create(connection)
    return table


@pytest.fixture
def api_client(engine, source, monkeypatch, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request, trusted_actor_facts
    from metatables.api.app.auth.local_actor import catalog_session
    from metatables.api.app.main import create_app
    from metatables.api.app.routes.table_introspection import data_source_provider
    from metatables.api.app.runtime import RuntimeConfig
    from metatables.api.backend.backends.contracts import OperationContext
    from metatables.api.backend.domain.permission_rules import TrustedActorFacts
    from metatables.api.backend.persistence.database import catalog_session_factory, upgrade_catalog
    from metatables.api.backend.persistence.models import DataSource

    upgrade_catalog(engine)
    factory = catalog_session_factory(engine)
    user = uuid4()
    with factory() as session:
        session.add(
            DataSource(
                uid=source.uid,
                created_by_user_uid=user,
                display_name="Contract database",
                class_type=source.class_type,
                configuration={},
                is_default=True,
                is_runtime=True,
            )
        )
        from metatables.api.backend.backends.registry import backend_for
        session.flush()
        backend_for(source).access.initialize(session)
        session.commit()
    factory.configure(info={"sql_security_resolver": lambda: backend_for(source)})

    def sessions():
        with factory() as session:
            from metatables.api.backend.backends.access import install_session_security
            from metatables.api.backend.backends.registry import backend_for
            install_session_security(session, lambda: backend_for(source))
            yield session
            if session.info.pop("physical_write_pending", False):
                session.commit()

    from fastapi import Depends

    def provider(session=Depends(catalog_session)):
        from metatables.api.backend.backends.registry import engine_descriptor

        borrow = engine_descriptor(source.class_type).borrow_request_transaction
        selected = replace(
            source,
            operation_context=OperationContext(
                source.uid,
                owner="request" if borrow else "adapter",
                session=session if borrow else None,
            ),
        )
        return SimpleNamespace(
            get=lambda uid, **kwargs: (
                selected if uid == source.uid else (_ for _ in ()).throw(ValueError("wrong source"))
            ),
            default_uid=lambda: source.uid,
        )

    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: false\n")
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=configuration))
    app.dependency_overrides[catalog_session] = sessions
    from metatables.api.app.routes.data_sources import registration_session
    app.dependency_overrides[registration_session] = sessions
    app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
        user, True, frozenset(), True
    )
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=True)
    app.dependency_overrides[data_source_provider] = provider
    from metatables.api.backend.integrations.runtime_data_sources import DataSourceMetadata

    metadata = DataSourceMetadata(
        uid=source.uid,
        class_type=source.class_type,
        status=source.status,
        display_name="Contract database",
        storage_access_mode="read_write",
        default_schema=source.connection.default_schema,

    )
    monkeypatch.setattr(
        "metatables.api.app.routes.table_response.response_data_source_provider",
        lambda request: SimpleNamespace(metadata=lambda uid: metadata),
    )
    with TestClient(app) as client:
        yield SimpleNamespace(http=client, factory=factory, user=user, app=app)

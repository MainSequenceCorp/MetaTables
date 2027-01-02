"""The installed client traverses real HTTP, catalog migrations and SQLite storage."""

import os
import socket
import subprocess
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
import uvicorn
from mainsequence.code_repository_context import GitCodeRepositorySourceContext


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_vite_registries_through_real_local_api(api_runtime, tmp_path):
    """Exercise browser URLs, proxy redirects and the API boundary together."""
    from pathlib import Path

    admin_directory = os.environ.get("METATABLES_TEST_ADMIN_DIR")
    if not admin_directory:
        pytest.skip("Set METATABLES_TEST_ADMIN_DIR to the adjacent Vite checkout")
    admin = Path(admin_directory)
    vite = admin / "node_modules/vite/bin/vite.js"
    assert vite.is_file()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proxy_url = f"http://127.0.0.1:{port}"
    with (tmp_path / "vite.log").open("w+") as log:
        process = subprocess.Popen(
            ["node", str(vite), "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
            cwd=admin, stdout=log, stderr=subprocess.STDOUT,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
                 "METATABLES_API_TARGET": api_runtime.url, "METATABLES_LOCAL_TOKEN": api_runtime.token},
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                assert process.poll() is None, "Vite exited during startup"
                try:
                    response = requests.get(proxy_url + "/api/meta-tables?limit=25&offset=0&ordering=physical_table_name", timeout=1)
                    break
                except requests.ConnectionError:
                    assert time.monotonic() < deadline, "Vite did not start"
                    time.sleep(0.05)
            assert response.status_code == 200, response.text
            assert response.history[0].status_code == 307
            assert response.url.startswith(proxy_url + "/api/meta-tables/")
            assert response.json()["count"] == 0
            response = requests.get(proxy_url + "/api/runtime-context/", timeout=3)
            assert response.status_code == 200, response.text
            context = response.json()
            assert context["local_mode"] is True
            assert context["api_endpoint"] == api_runtime.url
            assert context["hosted_environment"] is None
            assert context["data_source_selection"] == "runtime_binding"
            assert context["data_source_error"] is None
            assert context["data_source"]["class_type"] == "sqlite"
            for path in ("namespaces/?limit=200&offset=0", "time-index-table-updates/?limit=25&offset=0&search=prices"):
                response = requests.get(proxy_url + "/api/" + path, timeout=3)
                assert response.status_code == 200, response.text
                assert response.json()["results"] == []
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def empty_physical_database(url):
    """Without the catalog, and without the schemas of namespaces that an earlier test left (ADR 0042)."""
    from sqlalchemy import create_engine

    assert url.host == "127.0.0.1" and url.database == "metatables_test_physical"
    engine = create_engine(url.set(drivername="postgresql+psycopg2"))
    with engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
        for name in connection.exec_driver_sql(
                "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
        ).scalars().all():
            connection.exec_driver_sql(f'DROP SCHEMA "{name}" CASCADE')
        connection.exec_driver_sql("CREATE SCHEMA public")
    engine.dispose()


@pytest.fixture(params=["sqlite", "sqlite_override", "postgresql"])
def api_runtime(request, tmp_path, monkeypatch):
    from metatables.examples.tutorial import updaters as tutorial_updaters
    from metatables.examples.tutorial.migrations import migration

    # Existing runtime tests control the tutorial's draw; failure tests override it.
    monkeypatch.setattr(tutorial_updaters, 'random', lambda: 0.75)
    for model in (*migration.metatable_models, migration.alembic_registry):
        for attribute in (
            "__metatable__",
            "__metatable_uid__",
            "__metatable_data_source_uid__",
            "__metatable_physical_schema__",
            "__metatable_physical_table_name__",
            "__time_index_meta_table__",
        ):
            monkeypatch.setattr(model, attribute, None, raising=False)
    import mainsequence.code_repository_context as sdk_context
    import psycopg2
    from mainsequence.client import Secret
    from mainsequence.client.models_user import User

    from metatables.api.app.main import create_app
    from metatables.api.app.runtime import RuntimeConfig

    source = GitCodeRepositorySourceContext(
        repository_root=tmp_path / "checkout",
        canonical_repository_identity="https://example.test/team/project",
        repository_branch="test",
        repository_ref="refs/heads/test",
        commit_sha="a" * 40,
    )
    monkeypatch.setattr(sdk_context, "get_git_source_context", lambda **kw: source)
    monkeypatch.setattr(sdk_context, "validate_git_source_context", lambda: source)
    monkeypatch.setattr(
        sdk_context,
        "get_code_repository_context",
        lambda **kw: pytest.fail("Platform branch lookup is forbidden locally"),
    )
    monkeypatch.setattr(
        User,
        "get_authenticated_user_details",
        classmethod(
            lambda cls: SimpleNamespace(
                uid=str(user),
                is_active=True, is_organization_admin=True, active_team_uids=[],
            )
        ),
    )
    if request.param.startswith("sqlite"):
        monkeypatch.setattr(Secret, "get_by_uid", lambda *a, **kw: pytest.fail("SQLite must not request Secrets"))
        monkeypatch.setattr(
            psycopg2, "connect", lambda *a, **kw: pytest.fail("PostgreSQL is forbidden locally")
        )
    monkeypatch.setenv("METATABLES_LOCAL_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("METATABLES_LOCAL_TABLES_FILE", raising=False)
    monkeypatch.delenv("METATABLES_CATALOG_DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DATA_SOURCES_FILE", raising=False)
    monkeypatch.delenv("METATABLES_DATA_SOURCE_UID", raising=False)
    from metatables.models.base import _MetaTablesBaseObjectOrm

    monkeypatch.setattr(_MetaTablesBaseObjectOrm, "LOADERS", None)
    user = uuid4()
    token = "test-" + "x" * 48
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    configuration_file = tmp_path / "configuration.yaml"
    configuration_file.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    platform = None
    admin = [True]  # whether hosted requests sign the platform's admin flag; see as_person()
    if request.param.startswith("sqlite"):
        config = RuntimeConfig(
            configuration_path=configuration_file,
            local_mode=True,
            bind_host="127.0.0.1",
            bind_port=port,
            listener_fd=listener.fileno(),
            local_token=token,
        )
    else:
        url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
        catalog_url = os.environ.get("METATABLES_TEST_CATALOG_URL")
        if not url or not catalog_url:
            listener.close()
            pytest.skip("Run scripts/test_postgresql.py for the PostgreSQL adapter")
        from sqlalchemy.engine import make_url

        parsed = make_url(url)
        monkeypatch.setattr("mainsequence.client.Secret.get_by_uid", lambda uid, **kwargs: SimpleNamespace(value=__import__('pydantic').SecretStr('test-caller-password-seed')))
        empty_physical_database(parsed)
        request.addfinalizer(lambda: empty_physical_database(parsed))
        # Hosted ingress: the SDK request identity verifies real signed assertions.
        platform = request.getfixturevalue("platform_caller_assertions")
        from mainsequence.client.models_user import OrganizationEnvironment
        monkeypatch.setattr(OrganizationEnvironment, "get_by_uid", classmethod(
            lambda cls, uid, timeout=None: SimpleNamespace(
                uid=uid, name="Test", is_production=False, required_repository_branch="test")))

        def hosted_session(cls):
            session = requests.Session()
            session.headers[platform.header] = platform.sign(user, is_organization_admin=admin[0])
            return session

        monkeypatch.setattr(_MetaTablesBaseObjectOrm, "build_session", classmethod(hosted_session))
        # The branch's Harness Agent is a platform lookup; a hosted API makes it, so it
        # stands in here instead of failing the test (MetaTables #133).
        from metatables.contracts.runtime import HostedAgent
        monkeypatch.setattr("metatables.api.app.routes.runtime_context.branch_agent",
                            lambda: HostedAgent(uid=None, status="not_found"))
        # So is whether the caller is a workload User (ADR 0029): this caller is a person.
        monkeypatch.setattr("metatables.api.backend.integrations.platform_principals.caller_identity",
                            lambda uid: (False, None))
        # The deployment declares the runtime database and its migration Job sets it up
        # before the API starts; Settings cannot configure a hosted one (MetaTables #133).
        import metatables.api.app.configuration as deployment
        import metatables.api.app.runtime_database as declared
        from metatables.api.app.bootstrap import deploy_runtime_database

        # The URI must carry a password; a server with trust authentication ignores it.
        uri = parsed.set(drivername="postgresql", password=parsed.password or "trust-authentication")
        uri_uid = uuid4()
        monkeypatch.setattr(declared, "read_secret",
                            lambda name: (uri_uid, uri.render_as_string(hide_password=False)))
        monkeypatch.setattr(declared, "RUNTIME_LOGIN", parsed.username)
        monkeypatch.setattr(deployment, "DEPLOYMENT_CONFIGURATION", configuration_file)
        configuration_file.write_text(configuration_file.read_text() + (
            "runtime_database:\n  engine: postgresql\n  uri_secret: METATABLES_RUNTIME_DATABASE\n"
            "  tls:\n    mode: disable\n"))
        deploy_runtime_database(user)
        config = RuntimeConfig(local_mode=False, configuration_path=configuration_file)
    app = create_app(config)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)

    def stop_server():
        server.should_exit = True
        if thread.ident is not None:
            thread.join(5)
        listener.close()
        assert not thread.is_alive(), "Fixture API did not release its listener"

    # Setup can fail before yield; always release the server and its socket.
    request.addfinalizer(stop_server)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("METATABLES_API_URL", url)
    if request.param.startswith("sqlite"):
        monkeypatch.setenv("METATABLES_LOCAL_TOKEN", token)
    else:
        monkeypatch.delenv("METATABLES_LOCAL_TOKEN", raising=False)
    def request_headers():
        if config.local_mode:
            return {"X-MetaTables-Local-Token": token}
        return {platform.header: platform.sign(user, is_organization_admin=admin[0])}  # An assertion lives two minutes.

    def initialize():
        context = requests.get(url + "/runtime-context/", headers=request_headers(), timeout=5).json()
        if not config.local_mode:
            # The deployment set the runtime database up before the API started.
            assert context["bootstrap"]["active"], context["bootstrap"]
            return
        if not context["bootstrap"]["active"]:
            if request.param == "sqlite_override":
                candidate = dict(display_name="Custom SQLite", class_type="sqlite", configuration={"path": str(tmp_path / "custom-tables.sqlite")})
            else:
                candidate = context["bootstrap"]["candidate"]
            response = requests.post(url + "/runtime-bootstrap/configure/", headers=request_headers(), json=candidate, timeout=5)
            assert response.status_code == 200, response.text
            response = requests.post(url + "/runtime-bootstrap/migrate/", headers=request_headers(), timeout=30)
            assert response.status_code == 200, response.text
    initialize()
    result = SimpleNamespace(
        app=app, url=url, token=token, source=source, kind=request.param, headers=request_headers
    )

    def restart(*, branch=None):
        nonlocal app, server, thread, listener, source, config
        from dataclasses import replace

        server.should_exit = True
        thread.join(5)
        assert not thread.is_alive()
        listener.close()
        if branch is not None:
            source = replace(
                source, repository_branch=branch, repository_ref=f"refs/heads/{branch}"
            )
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        if config.local_mode:
            config = replace(config, listener_fd=listener.fileno())
        app = create_app(config)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        result.app, result.source = app, source
        initialize()

    result.restart = restart

    def as_person():
        """Act as an ordinary person from now on: admins hold every action (ADR 0024)."""
        monkeypatch.setattr("metatables.api.app.auth.boundary.local_operator_is_admin", lambda state: False)
        result.app.state.runtime.actor_facts_cache.seed(user, (frozenset(), False), expires_at=float("inf"))
        admin[0] = False  # a hosted API reads admin from the platform's signed assertion

    result.as_person = as_person
    try:
        yield result
    finally:
        stop_server()
        if request.param == "postgresql":
            from alembic import command
            from sqlalchemy import create_engine
            from sqlalchemy.engine import make_url

            from metatables.migrations import alembic_config_for_provider

            physical_url = make_url(os.environ["METATABLES_TEST_PHYSICAL_URL"]).set(
                drivername="postgresql+psycopg2"
            )
            cleanup = alembic_config_for_provider(
                migration, sqlalchemy_url=physical_url.render_as_string(hide_password=False)
            )
            cleanup.set_main_option("sqlalchemy.echo", "false")
            command.downgrade(cleanup, "base")
            engine = create_engine(physical_url)
            with engine.begin() as connection:
                from sqlalchemy import MetaData, Table

                Table(
                    migration.version_table, MetaData(), schema=migration.version_table_schema
                ).drop(connection, checkfirst=True)
            engine.dispose()


def catalog_table(model):
    """The catalog's table of a tutorial model, found the same way on every engine."""
    from metatables import MetaTable, TimeIndexMetaTable

    resource = TimeIndexMetaTable if hasattr(model, "__time_index_name__") else MetaTable
    return resource.get(namespace=model.__table__.schema, physical_table_name=model.__table__.name)


def test_real_tutorial(api_runtime):
    from alembic import command

    from metatables import MetaTable
    from metatables.client.runtime_context import get_runtime_context
    from metatables.examples.tutorial.migrations import migration
    from metatables.examples.tutorial.operations import read_returns, seed_assets
    from metatables.examples.tutorial.tables import Asset, DailyClose, DailyReturn
    from metatables.examples.tutorial.updaters import run_pipeline
    from metatables.migrations import alembic_config_for_provider

    context = get_runtime_context()
    if context.dialect == "sqlite":
        assert context.git_source is not None
        assert context.paramstyle == "qmark"
    else:
        assert context.git_source is None
    for iteration in range(2):
        if iteration:
            api_runtime.restart()
            assert get_runtime_context().data_source["uid"] == context.data_source["uid"]
        # Test-only schema fixture: application callers cannot receive DB connections.
        migration.ensure_alembic_registry()
        prepared = migration.prepare_for_alembic()
        uri = (f"sqlite:///{api_runtime.app.state.runtime.workspace.tables_path}"
               if context.dialect == "sqlite" else os.environ["METATABLES_TEST_PHYSICAL_URL"].replace("postgresql+psycopg:", "postgresql+psycopg2:").replace("postgresql:", "postgresql+psycopg2:"))
        config = alembic_config_for_provider(migration, sqlalchemy_url=uri)
        config.set_main_option("sqlalchemy.echo", "false")
        command.upgrade(config, "head")
        migration.finalize_metatable_catalog(prepared=prepared, alembic_revision="0002")
        assert len(seed_assets()) == 3
        assert run_pipeline()["completed"]
        if context.dialect == "sqlite":
            from metatables import TableUpdateRun
            runs = TableUpdateRun.filter()
            assert runs
            captured = [run.get_logs() for run in runs]
            assert any(any(row.event == "metatables.update.completed" for row in page.rows) for page in captured)
            assert all(page.availability == "available" for page in captured)
        for model, expected in ((Asset, 3), (DailyClose, 69), (DailyReturn, 66)):
            result = catalog_table(model).run_query(f"SELECT COUNT(*) AS n FROM {model.sql_name()}")
            assert result["ok"], result
            assert result["results"][0]["n"] == expected
        assert len(read_returns("SPY")) == 22

    from datetime import datetime, timezone

    from mainsequence.client.exceptions import BadRequestError

    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    price = catalog_table(DailyClose)
    latest = price.get_last_observation()
    assert len(latest) == 3
    assert all("_mt_rank" not in row for row in latest)
    precise = datetime(2026, 8, 1, 12, 30, 1, 123456, tzinfo=timezone.utc)

    def insert_price(symbol):
        return MetaTable.execute_operation(
            compile_sqlalchemy_statement(
                DailyClose.__table__.insert().values(time_index=precise, symbol=symbol, adjusted_close=12.5),
                operation="insert",
                data_source_uid=str(price.data_source_uid),
            )
        )

    insert_price("SPY")
    from metatables import TimeIndexTableRef

    frame = TimeIndexTableRef.from_physical_identity(
        schema=DailyClose.__table__.schema, table_name=DailyClose.__table__.name
    ).get_df_between_dates(
        start_date=precise, end_date=precise, dimension_filters={"symbol": ["SPY"]}
    )
    assert len(frame) == 1 and frame.iloc[0].adjusted_close == 12.5
    assert frame.index[0][0].microsecond == 123456
    with pytest.raises(BadRequestError):
        insert_price("SPY")  # Full-grain uniqueness is enforced by both engines.
    with pytest.raises(BadRequestError):
        insert_price("MISSING")  # Foreign keys are enforced by both engines.
    deleted = price.delete_after_date(precise, dimension_filters={"symbol": ["SPY"]})
    assert deleted["deleted_count"] == 1
    rows = price.run_query(f"SELECT COUNT(*) AS n FROM {DailyClose.sql_name()}")
    assert rows["results"][0]["n"] == 69
    if api_runtime.kind == "sqlite":
        original_source = context.data_source["uid"]
        api_runtime.restart(branch="another-unregistered-branch")
        # The kept descriptor stays valid for the unchanged DataSource; asking shows the branch.
        current = get_runtime_context(refresh=True)
        assert current.git_source != context.git_source
        assert current.data_source["uid"] == original_source
        assert len(MetaTable.filter(identifier="metatables_market_tutorial__asset")) == 1
        assert len(read_returns("SPY")) == 22
        api_runtime.restart(branch="test")
        assert get_runtime_context().data_source["uid"] == original_source
        assert len(read_returns("SPY")) == 22
    if api_runtime.kind == "sqlite_override":
        assert api_runtime.app.state.runtime.workspace.tables_path.name == "custom-tables.sqlite"


@pytest.mark.parametrize("api_runtime", ["sqlite", "sqlite_override", "postgresql"], indirect=True)
def test_example_setup_migrates_in_client_and_reuses_the_selected_runtime(api_runtime, monkeypatch):
    from metatables import MetaTable
    from metatables.api.backend.persistence.models import MetaTableGrant, NamespaceGrant
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial.operations import read_returns, seed_assets
    from metatables.examples.tutorial.tables import Asset
    from metatables.examples.tutorial.updaters import run_pipeline

    assert MetaTable.filter() == []
    first = setup_metatables()
    assert first['migrated'] is True
    assert first['revision'] == '0003'
    assert len(first['tables']) == 6
    assert all(table['provisioning_status'] == 'active' for table in first['tables'])
    # The migration script creates no sample rows or producers.
    asset = MetaTable.get(identifier='metatables_market_tutorial__asset')
    assert asset.run_query(f'SELECT COUNT(*) AS n FROM {Asset.sql_name()}')['results'][0]['n'] == 0
    assert len(seed_assets()) == 3
    assert run_pipeline()['completed']
    from metatables import TableUpdateRun
    invocations = TableUpdateRun.list_invocations()['results']
    assert len(invocations) == 1 and [head['label'] for head in invocations[0]['heads']] == ['DailyReturns']
    first_uid = invocations[0]['uid']
    saved_graph = TableUpdateRun.get_invocation_graph(first_uid)
    assert saved_graph['outcome'] == 'succeeded'
    # Opened from the head's own run, the graph is the same with that node selected.
    head_run = TableUpdateRun.get(uid=invocations[0]['heads'][0]['run_uid'])
    assert head_run.invocation_uid == first_uid
    opened = head_run.get_graph()
    assert opened['nodes'] == saved_graph['nodes'] and opened['selected_node_id'] == saved_graph['head_ids'][0]
    attempts = [node for node in saved_graph['nodes'] if node['kind'] == 'update']
    assert len(attempts) == 2
    assert all(node['state'] == 'succeeded' and node['run_uid'] for node in attempts)
    assert len({node['run_uid'] for node in attempts}) == 2
    assert len(read_returns('SPY')) == 22
    api_runtime.restart()
    assert TableUpdateRun.get_invocation_graph(first_uid) == saved_graph
    from metatables.examples.tutorial.updaters import RecordedPrices
    with monkeypatch.context() as failure:
        def fail_prices(self):
            raise RuntimeError('intentional price failure')
        failure.setattr(RecordedPrices, 'update', fail_prices)
        with pytest.raises(RuntimeError, match='intentional price failure'):
            run_pipeline()
    failed = TableUpdateRun.list_invocations(outcome='failed')['results']
    assert len(failed) == 1
    failed_graph = TableUpdateRun.get_invocation_graph(failed[0]['uid'])
    assert {node['label']: node['state'] for node in failed_graph['nodes'] if node['kind'] == 'update'} == {
        'DailyReturns': 'blocked', 'RecordedPrices': 'failed'}
    # The blocked head was never executed.
    assert failed[0]['heads'][0]['state'] == 'blocked' and failed[0]['heads'][0]['run_uid'] is None
    assert TableUpdateRun.get_invocation_graph(first_uid) == saved_graph
    if api_runtime.kind.startswith('sqlite'):
        for node in failed_graph['nodes']:
            if node['kind'] == 'update' and node['run_uid']:
                logs = TableUpdateRun.get(uid=node['run_uid']).get_logs()
                assert any(row.event == 'metatables.update.failed' for row in logs.rows)
                assert all(row.run_uid == node['run_uid'] for row in logs.rows)
    second = setup_metatables()
    assert second['migrated'] is False
    assert second['data_source_uid'] == first['data_source_uid']
    assert {table['meta_table_uid'] for table in second['tables']} == {table['meta_table_uid'] for table in first['tables']}
    assert len(read_returns('SPY')) == 22
    headers = api_runtime.headers()
    response = requests.post(api_runtime.url + '/application-migrations/upgrade/', headers=headers,
                             json={'provider': 'unapproved.module:execute'}, timeout=5)
    assert response.status_code == 404
    response = requests.post(api_runtime.url + '/application-migrations/upgrade/', headers=headers,
                             json={'provider': 'market-tutorial', 'data_source_uid': str(uuid4())}, timeout=5)
    assert response.status_code == 404
    runtime = api_runtime.app.state.runtime
    with runtime.bootstrap.factory() as session:
        for grant in [*session.query(MetaTableGrant).all(), *session.query(NamespaceGrant).all()]:
            grant.access_level = 'data_viewer'
        session.commit()
    api_runtime.as_person()
    with pytest.raises(Exception):
        setup_metatables()
    assert len(read_returns('SPY')) == 22


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_tutorial_selected_roots_use_library_dependency_execution_and_failure_states(
    api_runtime, monkeypatch
):
    from metatables import TableUpdateRun
    from metatables.client.runtime_context import get_runtime_context
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial import updaters
    from metatables.examples.tutorial.operations import read_returns, read_volatility, seed_assets
    from metatables.examples.tutorial.tables import DailyClose, DailyReturn, RollingVolatility

    context = get_runtime_context()
    assert context.local_mode and context.dialect == "sqlite"
    source_uid = context.data_source["uid"]
    first = setup_metatables()
    assert first['revision'] == '0003' and first['data_source_uid'] == source_uid
    for model in (DailyClose, DailyReturn, RollingVolatility):
        assert str(catalog_table(model).data_source_uid) == source_uid
    seed_assets()
    snapshots = {}
    return_update_uids = set()
    original_volatility_update = updaters.RollingVolatility.update

    for root, root_label in (("returns", "DailyReturns"), ("volatility", "RollingVolatility")):
        for fails in (False, True):
            before = {item['uid'] for item in TableUpdateRun.list_invocations()['results']}
            calculated_volatility = []

            def calculate_volatility(self):
                calculated_volatility.append(True)
                return original_volatility_update(self)

            with monkeypatch.context() as attempt:
                attempt.setattr(updaters, 'random', lambda: 0.25 if fails else 0.75)
                attempt.setattr(updaters.RollingVolatility, 'update', calculate_volatility)
                if fails:
                    with pytest.raises(RuntimeError, match='Simulated DailyReturns failure'):
                        updaters.run_pipeline(root)
                else:
                    result = updaters.run_pipeline(root)
                    assert result['completed'] and result['root'] == root_label

            roots = [item for item in TableUpdateRun.list_invocations()['results'] if item['uid'] not in before]
            assert len(roots) == 1
            graph = TableUpdateRun.get_invocation_graph(roots[0]['uid'])
            assert graph['outcome'] == ('failed' if fails else 'succeeded')
            nodes = {node['label']: node for node in graph['nodes'] if node['kind'] == 'update'}
            expected = {'RecordedPrices': 'succeeded', 'DailyReturns': 'failed' if fails else 'succeeded'}
            if root == 'volatility':
                expected['RollingVolatility'] = 'blocked' if fails else 'succeeded'
            assert {label: node['state'] for label, node in nodes.items()} == expected
            # The head is the invocation's one head; it has an execution unless it was blocked.
            assert graph['head_ids'] == [nodes[root_label]['id']]
            assert roots[0]['heads'][0]['run_uid'] == nodes[root_label]['run_uid']
            assert (nodes[root_label]['run_uid'] is None) == (nodes[root_label]['state'] == 'blocked')
            return_update_uids.add(nodes['DailyReturns']['uid'])
            assert len(calculated_volatility) == (1 if root == 'volatility' and not fails else 0)
            snapshots[roots[0]['uid']] = graph

    assert len(return_update_uids) == 1  # Same producer: root in one invocation, dependency in another.
    assert len(read_returns('SPY')) == 22
    assert len(read_volatility('SPY')) == 18
    for uid, snapshot in snapshots.items():
        assert TableUpdateRun.get_invocation_graph(uid) == snapshot
    second = setup_metatables()
    assert not second['migrated']
    assert {table['meta_table_uid'] for table in first['tables']} == {table['meta_table_uid'] for table in second['tables']}
    assert TableUpdateRun.list_invocations()['count'] == 4
    assert len(read_returns('SPY')) == 22 and len(read_volatility('SPY')) == 18


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_local_runtime_requires_token_and_keeps_descriptor_secret_free(api_runtime):
    headers = {"X-MetaTables-Local-Token": api_runtime.token}
    response = requests.get(api_runtime.url + "/runtime-context/", headers=headers, timeout=3)
    assert response.status_code == 200
    payload = response.json()
    workspace = api_runtime.app.state.runtime.workspace
    assert payload["bootstrap"]["candidate"]["configuration"]["path"] == str(workspace.tables_path)
    assert "connection" not in payload["data_source"]
    assert not {"environment_uid", "environment_name", "scope_uid", "scope_kind"}.intersection(payload)
    assert (
        requests.get(
            api_runtime.url + "/runtime-context/",
            headers={**headers, "X-MetaTables-Local-Token": "wrong-token"},
            timeout=3,
        ).status_code
        == 401
    )

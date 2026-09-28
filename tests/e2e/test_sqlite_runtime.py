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


@pytest.fixture(params=["sqlite", "sqlite_override", "postgresql"])
def api_runtime(request, tmp_path, monkeypatch):
    from examples.tutorial.migrations import migration
    from examples.tutorial.tables import Asset, DailyClose, DailyReturn

    for model in (Asset, DailyClose, DailyReturn, migration.alembic_registry):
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

    from api.app.main import create_app
    from api.app.runtime import RuntimeConfig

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
                is_active=True,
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
    if request.param == "sqlite_override":
        monkeypatch.setenv("METATABLES_LOCAL_TABLES_FILE", str(tmp_path / "custom-tables.sqlite"))
    monkeypatch.delenv("METATABLES_CATALOG_DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DATA_SOURCES_FILE", raising=False)
    monkeypatch.delenv("METATABLES_DATA_SOURCE_UID", raising=False)
    from metatables.models import _MetaTablesBaseObjectOrm

    monkeypatch.setattr(_MetaTablesBaseObjectOrm, "LOADERS", None)
    user = uuid4()
    token = "test-" + "x" * 48
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    if request.param.startswith("sqlite"):
        config = RuntimeConfig(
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
        from sqlalchemy.orm import Session

        from api.app import runtime
        from api.app.auth import boundary
        from api.app.auth.caller_assertions import AuthenticatedCaller
        from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
        from api.backend.integrations.data_source_provider import LocalDataSourceClient
        from api.backend.integrations.runtime_data_sources import (
            ConnectionSettings,
            RuntimeDataSource,
        )
        from api.backend.persistence.actor_membership import ActorMembershipRepository
        from api.backend.persistence.catalog import CatalogRepository
        from api.backend.persistence.database import create_catalog_engine, upgrade_catalog

        parsed = make_url(url)
        assert parsed.host == "127.0.0.1" and parsed.database == "metatables_test_physical"
        uid = uuid4()
        capabilities = DataSourceCapabilities(
            uid=uid,
            storage_access_mode="read_write",
            default_schema="public",
            enabled_capabilities=CAPABILITIES
            - {
                "supports_timescale_extension",
                "supports_hypertables",
                "supports_retention_policy",
                "supports_compression_policy",
            },
        )
        settings = ConnectionSettings(
            host=parsed.host,
            port=parsed.port,
            database_name=parsed.database,
            database_user=parsed.username,
            password=None,
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        )
        physical = RuntimeDataSource(
            uid, "postgresql", "AVAILABLE", capabilities, settings
        )
        monkeypatch.setattr(
            runtime, "_hosted_data_sources", lambda: LocalDataSourceClient({uid: physical})
        )
        monkeypatch.setenv("METATABLES_DATA_SOURCE_UID", str(uid))
        monkeypatch.setenv("METATABLES_CATALOG_DATABASE_URL", catalog_url)
        engine = create_catalog_engine(catalog_url)
        upgrade_catalog(engine)
        with Session(engine) as session:
            pass
            session.commit()
        engine.dispose()
        monkeypatch.setattr(
            boundary,
            "configured_verifier",
            lambda: SimpleNamespace(
                verify=lambda assertion: SimpleNamespace(
                    user_uid=str(user),
                    release_uid=str(uuid4()),
                    issued_at=1,
                    expires_at=2,
                )
            ),
        )

        def hosted_session(cls):
            session = requests.Session()
            session.headers["X-MainSequence-Caller-Assertion"] = "verified-test-ingress"
            return session

        monkeypatch.setattr(_MetaTablesBaseObjectOrm, "build_session", classmethod(hosted_session))
        config = RuntimeConfig(local_mode=False)
    app = create_app(config)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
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
    result = SimpleNamespace(
        app=app, url=url, token=token, source=source, kind=request.param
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

    result.restart = restart
    try:
        yield result
    finally:
        server.should_exit = True
        thread.join(5)
        listener.close()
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


def test_real_tutorial(api_runtime):
    from examples.tutorial.operations import read_returns, seed_assets
    from examples.tutorial.tables import Asset, DailyClose, DailyReturn
    from examples.tutorial.updaters import run_pipeline
    from metatables import MetaTable
    from metatables.cli.migrations import upgrade
    from metatables.runtime_context import get_runtime_context

    context = get_runtime_context()
    if context.dialect == "sqlite":
        assert context.git_source is not None
        assert not any("postgresql" in name or "timescale" in name for name in context.capabilities)
    else:
        assert context.git_source is None
    for iteration in range(2):
        if iteration:
            api_runtime.restart()
            assert get_runtime_context().data_source["uid"] == context.data_source["uid"]
        upgrade(
            target_revision="head",
            provider="examples.tutorial.migrations:migration",
            timeout=30,
            ttl_seconds=900,
            json_output=True,
        )
        assert len(seed_assets()) == 3
        assert run_pipeline()["completed"]
        for model, expected in ((Asset, 3), (DailyClose, 69), (DailyReturn, 66)):
            table = MetaTable.get(identifier=model.__metatable_identifier__)
            result = table.run_query(f'SELECT COUNT(*) AS n FROM "{table.physical_table_name}"')
            assert result["ok"], result
            assert result["results"][0]["n"] == expected
        assert len(read_returns("SPY")) == 22

    from datetime import datetime, timezone

    from mainsequence.client.exceptions import BadRequestError
    from sqlalchemy import MetaData

    from metatables import TimeIndexMetaTable
    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    price = TimeIndexMetaTable.get(identifier=DailyClose.__metatable_identifier__)
    latest = price.get_last_observation()
    assert len(latest) == 3
    assert all("_mt_rank" not in row for row in latest)
    physical = DailyClose.__table__.to_metadata(MetaData(), schema=price.physical_schema)
    precise = datetime(2026, 8, 1, 12, 30, 1, 123456, tzinfo=timezone.utc)

    def insert_price(symbol):
        return MetaTable.execute_operation(
            compile_sqlalchemy_statement(
                physical.insert().values(time_index=precise, symbol=symbol, adjusted_close=12.5),
                operation="insert",
                scope_tables=[{"meta_table_uid": price.uid, "access": "write"}],
            )
        )

    insert_price("SPY")
    from metatables import TimeIndexTableRef

    frame = TimeIndexTableRef.from_identifier(
        DailyClose.__metatable_identifier__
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
    rows = price.run_query(f'SELECT COUNT(*) AS n FROM "{price.physical_table_name}"')
    assert rows["results"][0]["n"] == 69
    if api_runtime.kind == "sqlite":
        original_source = context.data_source["uid"]
        api_runtime.restart(branch="another-unregistered-branch")
        isolated = get_runtime_context()
        assert isolated.git_source != context.git_source
        assert isolated.data_source["uid"] != original_source
        assert MetaTable.filter(identifier=Asset.__metatable_identifier__) == []
        api_runtime.restart(branch="test")
        assert get_runtime_context().data_source["uid"] == original_source
        assert len(read_returns("SPY")) == 22
    if api_runtime.kind == "sqlite_override":
        assert api_runtime.app.state.runtime.workspace.tables_path.name == "custom-tables.sqlite"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_local_runtime_rejects_wrong_source_and_keeps_descriptor_secret_free(api_runtime):
    import json

    from metatables.runtime_context import local_source_descriptor, local_source_header

    headers = {
        "X-MetaTables-Local-Token": api_runtime.token,
        "X-MetaTables-Git-Source": local_source_header(),
    }
    response = requests.get(api_runtime.url + "/runtime-context/", headers=headers, timeout=3)
    assert response.status_code == 200
    payload = response.json()
    workspace = api_runtime.app.state.runtime.workspace
    assert str(workspace.catalog_path) not in response.text
    assert str(workspace.tables_path) not in response.text
    assert "connection" not in payload["data_source"]
    assert not {"environment_uid", "environment_name", "scope_uid", "scope_kind"}.intersection(payload)
    for changed in ("repository_branch", "commit_sha", "repository_root"):
        wrong = {**local_source_descriptor(), changed: "wrong-source"}
        result = requests.get(
            api_runtime.url + "/runtime-context/",
            headers={**headers, "X-MetaTables-Git-Source": json.dumps(wrong)},
            timeout=3,
        )
        assert result.status_code == 409
    assert (
        requests.get(
            api_runtime.url + "/runtime-context/",
            headers={**headers, "X-MetaTables-Local-Token": "wrong-token"},
            timeout=3,
        ).status_code
        == 401
    )

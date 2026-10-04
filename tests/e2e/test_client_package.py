"""Public-package and CLI smoke checks."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from metatables import (
    DataSource,
    MetaTable,
    TableUpdateRun,
    TimeIndexMetaTable,
    TimeIndexTableUpdate,
    TimeIndexTableUpdateDetails,
)
from metatables.cli.app import app


def test_unconfigured_metatable_client_uses_automatic_discovery(monkeypatch):
    from mainsequence import code_repository_context

    from metatables import endpoint

    monkeypatch.delenv("METATABLES_API_URL", raising=False)
    endpoint.reset_api_endpoint()
    monkeypatch.setattr(code_repository_context, "resolve_organization_environment_uid", lambda operation: "environment")
    monkeypatch.setattr(endpoint, "_discover", lambda generation, environment_uid: endpoint.ApiEndpoint("https://automatic.test"))
    assert MetaTable.ROOT_URL is None
    assert MetaTable.get_object_url() == "https://automatic.test/meta-tables"
    endpoint.reset_api_endpoint()


def test_metatables_cli_imports_and_shows_commands_without_credentials():
    response = CliRunner().invoke(app, ["--help"])
    assert response.exit_code == 0
    assert "MetaTables service and client commands" in response.stdout
    assert "serve" in response.stdout


def test_local_client_token_is_isolated_from_platform_and_hosted_sessions(monkeypatch, stub_git_source):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18473")
    monkeypatch.setenv("METATABLES_LOCAL_TOKEN", "local-private-token" * 3)
    from mainsequence.client import Secret as PlatformSecret
    platform_session = PlatformSecret.build_session()
    with MetaTable.build_session() as session:
        assert session is not platform_session
        assert session.headers["X-MetaTables-Local-Token"] == "local-private-token" * 3
    assert "X-MetaTables-Local-Token" not in platform_session.headers
    from metatables.endpoint import ApiEndpoint, api_endpoint_scope
    with api_endpoint_scope(ApiEndpoint("https://metatables.example.test", release_uid="hosted-release")):
        assert MetaTable.build_session() is not platform_session
        assert "X-MetaTables-Local-Token" not in MetaTable.build_session().headers


@pytest.mark.parametrize(
    ("model", "path"),
    [
        (MetaTable, "meta-tables"),
        (TimeIndexMetaTable, "time-index-meta-tables"),
        (TimeIndexTableUpdate, "time-index-table-updates"),
        (TimeIndexTableUpdateDetails, "time-index-table-update-details"),
        (TableUpdateRun, "table-update-runs"),
    ],
)
def test_client_uses_resource_endpoint_paths(monkeypatch, model, path):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18501")
    assert model.get_object_url() == f"http://127.0.0.1:18501/{path}"


def test_named_update_run_lookup_uses_metatables_origin(monkeypatch):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18501")
    assert TimeIndexTableUpdate.get_object_url("TableUpdateRun") == (
        "http://127.0.0.1:18501/table-update-runs"
    )


def test_effective_data_source_is_an_api_owned_projection():
    from mainsequence.client import Secret as PlatformSecret
    assert not issubclass(DataSource, PlatformSecret)
    assert not hasattr(DataSource, "get_runtime_connection")
    assert "organization_uid" not in DataSource.model_fields


def test_local_url_configures_all_metatables_models(monkeypatch):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18502/")
    for model, path in (
        (MetaTable, "meta-tables"),
        (TimeIndexMetaTable, "time-index-meta-tables"),
        (TimeIndexTableUpdate, "time-index-table-updates"),
        (TimeIndexTableUpdateDetails, "time-index-table-update-details"),
        (TableUpdateRun, "table-update-runs"),
    ):
        assert model.ROOT_URL is None
        assert model.get_object_url() == f"http://127.0.0.1:18502/{path}"
    assert TimeIndexTableUpdate.get_object_url("TableUpdateRun") == (
        "http://127.0.0.1:18502/table-update-runs"
    )
    from mainsequence.client import Secret as PlatformSecret
    assert not issubclass(DataSource, PlatformSecret)
    assert not hasattr(DataSource, "get_runtime_connection")
    assert "organization_uid" not in DataSource.model_fields




def test_unsupported_cli_actions_fail_before_any_transport(monkeypatch):
    from metatables.cli import app as cli_module
    monkeypatch.setattr(cli_module, '_execute', lambda *_: pytest.fail('Unsupported action attempted transport'))
    runner = CliRunner()
    for args, message in (
        (['meta-table', 'can_view', 'table-uid'], 'no public API endpoint'),
        (['time-index-table', 'search', 'balance', '--mode', 'description'], 'Use search or column'),
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 2
        assert message in result.output
    for args in (['time-index-table', 'refresh-search-index', 'table-uid'],
                 ['time-index-table', 'search', 'balance', '--q-embedding', '0.1,0.2']):
        assert runner.invoke(app, args).exit_code == 2


def test_cli_search_ranks_by_meaning_and_keeps_column_mode(monkeypatch):
    from metatables import TableSearchHit, TableSearchResult
    from metatables.cli import app as cli_module

    calls = []
    monkeypatch.setattr(cli_module, '_execute', lambda operation: calls.append(operation()))
    monkeypatch.setattr(TimeIndexMetaTable, 'column_search', lambda q, **kwargs: {'columns': [q]})
    table = TimeIndexMetaTable.model_construct(uid='table-uid', identifier='ledger.balance',
                                               physical_table_name='ledger__balance')
    searched = []

    def search(q, *, limit, **filters):
        searched.append((q, limit, filters))
        return TableSearchResult(q=q, semantic=False, hits=[
            TableSearchHit.model_construct(table=table, score=0.03, matched_columns=['balance'])])

    monkeypatch.setattr(TimeIndexMetaTable, 'search', search)
    result = CliRunner().invoke(app, ['time-index-table', 'search', 'account balances', '--limit', '5'])
    assert result.exit_code == 0, result.output
    assert searched == [('account balances', 5, {})]
    assert 'ledger.balance' in result.output and 'columns: balance' in result.output
    assert 'keywords only' in result.output
    result = CliRunner().invoke(app, ['time-index-table', 'search', 'balance', '--mode', 'column'])
    assert result.exit_code == 0, result.output
    assert calls == [{'columns': ['balance']}]


def test_client_has_no_database_storage_factories():
    from metatables import SessionDataSource
    assert not hasattr(DataSource, 'create_duckdb')
    assert not hasattr(DataSource, 'get_or_create_duck_db')
    assert not hasattr(SessionDataSource, 'set_local_db')
def test_sdk_compatibility_requires_platform_secrets(monkeypatch):
    from mainsequence.client import Secret

    from metatables.sdk_compat import require_sdk_capabilities
    monkeypatch.setattr(Secret, "get_by_uid", None)
    with pytest.raises(ImportError, match="compatible mainsequence SDK"):
        require_sdk_capabilities()

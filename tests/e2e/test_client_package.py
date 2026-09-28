"""Public-package and CLI smoke checks."""

from __future__ import annotations

from types import SimpleNamespace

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


def test_unconfigured_metatable_client_requires_own_api_url(monkeypatch):
    monkeypatch.delenv("METATABLES_API_URL", raising=False)
    assert MetaTable.ROOT_URL is None
    with pytest.raises(RuntimeError, match="transport is not configured"):
        MetaTable.get_object_url()


def test_metatables_cli_imports_and_shows_commands_without_credentials():
    response = CliRunner().invoke(app, ["--help"])
    assert response.exit_code == 0
    assert "MetaTables service and client commands" in response.stdout
    assert "serve" in response.stdout


def test_local_client_token_is_isolated_from_platform_and_hosted_sessions(monkeypatch):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:8001")
    monkeypatch.setenv("METATABLES_LOCAL_TOKEN", "local-private-token" * 3)
    platform_session = DataSource.build_session()
    with MetaTable.build_session() as session:
        assert session is not platform_session
        assert session.headers["X-MetaTables-Local-Token"] == "local-private-token" * 3
    assert "X-MetaTables-Local-Token" not in platform_session.headers
    monkeypatch.setenv("METATABLES_API_URL", "https://metatables.example.test")
    assert MetaTable.build_session() is platform_session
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
    monkeypatch.setattr(model, "ROOT_URL", "https://metatables.test")
    assert model.get_object_url() == f"https://metatables.test/{path}"


def test_named_update_run_lookup_uses_metatables_origin(monkeypatch):
    monkeypatch.setattr(TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test")
    assert TimeIndexTableUpdate.get_object_url("TableUpdateRun") == (
        "https://metatables.test/table-update-runs"
    )


def test_platform_data_source_delegates_to_sdk():
    from mainsequence.client import DataSource as SDKDataSource
    assert DataSource.get_object_url() == SDKDataSource.get_object_url()


def test_release_url_configures_all_metatables_models(monkeypatch):
    monkeypatch.setenv("METATABLES_API_URL", "https://release-uid.fapi.example.test/")
    for model, path in (
        (MetaTable, "meta-tables"),
        (TimeIndexMetaTable, "time-index-meta-tables"),
        (TimeIndexTableUpdate, "time-index-table-updates"),
        (TimeIndexTableUpdateDetails, "time-index-table-update-details"),
        (TableUpdateRun, "table-update-runs"),
    ):
        assert model.ROOT_URL is None
        assert model.get_object_url() == f"https://release-uid.fapi.example.test/{path}"
    assert TimeIndexTableUpdate.get_object_url("TableUpdateRun") == (
        "https://release-uid.fapi.example.test/table-update-runs"
    )
    from mainsequence.client import DataSource as SDKDataSource
    assert DataSource.get_object_url() == SDKDataSource.get_object_url()


def test_local_duckdb_descriptor_never_calls_platform_or_catalog(monkeypatch, tmp_path):
    from mainsequence.client import DataSource as SDKDataSource

    from metatables import models

    def unexpected(*args, **kwargs):
        pytest.fail("Local descriptor attempted a network request")

    monkeypatch.setattr(models, "make_request", unexpected)
    monkeypatch.setattr(SDKDataSource, "get_by_uid", unexpected)
    monkeypatch.setenv("METATABLES_LOCAL_DATA_PATH", str(tmp_path))
    first = DataSource.create_duckdb(display_name="Test DuckDB")
    second = DataSource.get_or_create_duck_db(display_name="Another name")
    assert first.uid == second.uid
    assert first.class_type == "duck_db"
    assert first.display_name == "Test DuckDB"
    monkeypatch.setenv("METATABLES_LOCAL_DATA_PATH", str(tmp_path / "other"))
    assert DataSource.create_duckdb().uid != first.uid


def test_unsupported_cli_actions_fail_before_any_transport(monkeypatch):
    from metatables.cli import app as cli_module
    monkeypatch.setattr(cli_module, '_execute', lambda *_: pytest.fail('Unsupported action attempted transport'))
    runner = CliRunner()
    for args in (
        ['meta-table', 'can_view', 'table-uid'],
        ['time-index-table', 'refresh-search-index', 'table-uid'],
        ['time-index-table', 'search', 'balance', '--mode', 'description'],
        ['time-index-table', 'search', 'balance', '--q-embedding', '0.1,0.2'],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 2
        assert 'no public API endpoint' in result.output or 'not available' in result.output


def test_cli_search_defaults_to_supported_column_search(monkeypatch):
    from metatables.cli import app as cli_module
    calls = []
    monkeypatch.setattr(cli_module, '_execute', lambda operation: calls.append(operation()))
    monkeypatch.setattr(TimeIndexMetaTable, 'column_search', lambda q, **kwargs: {'columns': [q]})
    monkeypatch.setattr(TimeIndexMetaTable, 'description_search', lambda *_args, **_kwargs: pytest.fail('Unsupported search called'))
    result = CliRunner().invoke(app, ['time-index-table', 'search', 'balance'])
    assert result.exit_code == 0, result.output
    assert calls[0]['mode'] == 'column' and calls[0]['column'] == {'columns': ['balance']}


def test_selecting_local_storage_does_not_mutate_remote_resources(monkeypatch, tmp_path):
    from metatables import PodDataSource, models
    monkeypatch.setattr(models, 'make_request', lambda *_a, **_k: pytest.fail('Local selection attempted network access'))
    monkeypatch.setattr(MetaTable, 'filter', lambda *_a, **_k: pytest.fail('Local selection attempted remote pruning'))
    monkeypatch.setenv('METATABLES_LOCAL_DATA_PATH', str(tmp_path))
    source = DataSource(uid='d29f7cd6-8f13-4d0b-bc12-31559d2b7bf0', class_type='sqlite')
    pod = PodDataSource()
    pod.set_local_db(data_source=source)
    assert pod.data_source.uid == source.uid

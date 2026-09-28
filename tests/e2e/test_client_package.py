"""Public-package and CLI smoke checks independent of Django TS routes."""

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


def test_unconfigured_metatable_client_refuses_legacy_django_fallback(monkeypatch):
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
def test_extracted_client_keeps_original_endpoint_paths(monkeypatch, model, path):
    monkeypatch.setattr(model, "ROOT_URL", "https://metatables.test")
    assert model.get_object_url() == f"https://metatables.test/{path}"


def test_named_update_run_lookup_stays_on_the_new_service(monkeypatch):
    monkeypatch.setattr(TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test")
    assert TimeIndexTableUpdate.get_object_url("TableUpdateRun") == (
        "https://metatables.test/table-update-runs"
    )


def test_platform_data_source_still_uses_django_api():
    assert DataSource.get_object_url().endswith("/api/v1/data-sources")


def test_release_url_configures_all_metatables_models_without_django_fallback(monkeypatch):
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
    assert DataSource.get_object_url().endswith("/api/v1/data-sources")


def test_platform_duckdb_client_call_keeps_django_contract(monkeypatch):
    from metatables import models

    calls = []

    def fake_request(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            status_code=201,
            json=lambda: {"uid": "test-source", "class_type": "duck_db", "status": "AVAILABLE"},
        )

    monkeypatch.setattr(models, "make_request", fake_request)
    source = DataSource.get_or_create_duck_db(display_name="Test DuckDB")
    assert source.uid == "test-source"
    assert len(calls) == 1
    assert calls[0]["r_type"] == "POST"
    assert calls[0]["url"].endswith("/api/v1/data-sources/get-or-create-duck-db/")
    assert calls[0]["payload"] == {"json": {"display_name": "Test DuckDB"}}

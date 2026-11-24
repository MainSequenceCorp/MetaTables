"""Compiler defaults come from the selected API, without caller configuration."""

from unittest.mock import Mock

import pytest
from sqlalchemy import Integer, column, select, table

from metatables import DataSourceResolutionError
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.contracts.runtime import RuntimeContext

SOURCE_UID = "00000000-0000-0000-0000-000000000001"
OTHER_UID = "00000000-0000-0000-0000-000000000002"
DIALECTS = [("postgresql", "pyformat"), ("sqlite", "qmark"), ("mysql", "pyformat"), ("mssql", "qmark")]


def context(**changes):
    return RuntimeContext(**{
        "git_source": None, "dialect": "postgresql", "paramstyle": "pyformat",
        "data_source": {"uid": SOURCE_UID}, "default_schema": "public", **changes,
    })


@pytest.fixture
def runtime(monkeypatch):
    resolve = Mock(return_value=context())
    monkeypatch.setattr("metatables.client.runtime_context.get_runtime_context", resolve)
    return resolve


def statement():
    relation = table("demo", column("uid", Integer))
    return select(relation).where(relation.c.uid == 7)


@pytest.mark.parametrize("dialect,paramstyle", DIALECTS)
def test_no_source_or_dialect_configuration_is_needed(runtime, dialect, paramstyle):
    runtime.return_value = context(dialect=dialect, paramstyle=paramstyle)
    result = compile_sqlalchemy_statement(statement(), operation="select")
    assert result.data_source_uid == SOURCE_UID
    assert result.dialect == dialect
    assert result.statement.paramstyle == paramstyle
    assert (result.statement.parameters == [7] if paramstyle == "qmark"
            else list(result.statement.parameters.values()) == [7])
    runtime.assert_called_once_with()


@pytest.mark.parametrize("operation", ["insert", "update", "delete"])
def test_mutations_use_the_same_automatic_runtime_source(runtime, operation):
    from sqlalchemy import Column, MetaData, Table

    relation = Table("demo", MetaData(), Column("uid", Integer))
    sql = {"insert": relation.insert().values(uid=7),
           "update": relation.update().values(uid=8), "delete": relation.delete()}[operation]
    result = compile_sqlalchemy_statement(sql, operation=operation)
    assert result.data_source_uid == SOURCE_UID


@pytest.mark.parametrize("source", [None, {}, {"uid": None}, {"uid": ""}, {"uid": "  "}, {"uid": 7}])
def test_missing_or_invalid_source_has_a_metatables_error(runtime, source):
    runtime.return_value = context(data_source=source)
    with pytest.raises(DataSourceResolutionError, match="DataSource"):
        compile_sqlalchemy_statement(statement(), operation="select")


def test_unavailable_source_cannot_be_used_even_with_a_uid(runtime):
    runtime.return_value = context(data_source_error="data_source_unavailable")
    with pytest.raises(DataSourceResolutionError, match="no usable runtime DataSource"):
        compile_sqlalchemy_statement(statement(), operation="select")


@pytest.mark.parametrize("dialect,paramstyle", [(None, None), ("postgresql", None), ("postgresql", "qmark")])
def test_runtime_must_supply_coherent_sql_metadata(runtime, dialect, paramstyle):
    runtime.return_value = context(dialect=dialect, paramstyle=paramstyle)
    with pytest.raises(DataSourceResolutionError, match="inconsistent DataSource SQL dialect"):
        compile_sqlalchemy_statement(statement(), operation="select")


def test_an_api_of_another_version_says_to_install_the_same_one(runtime):
    """An API before 0.1.71 binds SQLite by name (#121); this client compiles by position."""
    runtime.return_value = context(dialect="sqlite", paramstyle="named")
    with pytest.raises(DataSourceResolutionError, match="binds sqlite statements with 'named'.*same mainsequence-metatable version"):
        compile_sqlalchemy_statement(statement(), operation="select")


def test_explicit_source_uses_runtime_dialect_only_when_it_matches(runtime):
    assert compile_sqlalchemy_statement(statement(), operation="select", data_source_uid=SOURCE_UID).dialect == "postgresql"
    with pytest.raises(DataSourceResolutionError, match="differs from the API runtime"):
        compile_sqlalchemy_statement(statement(), operation="select", data_source_uid=OTHER_UID)


def test_explicit_dialect_cannot_misdescribe_the_automatic_source(runtime):
    with pytest.raises(DataSourceResolutionError, match="dialect differs"):
        compile_sqlalchemy_statement(statement(), operation="select", dialect="mysql")


def test_explicit_paramstyle_must_match_the_runtime_dialect(runtime):
    with pytest.raises(ValueError, match="dialect and paramstyle do not match"):
        compile_sqlalchemy_statement(statement(), operation="select", paramstyle="qmark")


@pytest.mark.parametrize("dialect,paramstyle", DIALECTS)
def test_explicit_source_and_dialect_preserve_offline_compilation(runtime, dialect, paramstyle):
    runtime.side_effect = AssertionError("Offline compilation consulted an API")
    result = compile_sqlalchemy_statement(statement(), operation="select", data_source_uid=OTHER_UID, dialect=dialect)
    assert result.data_source_uid == OTHER_UID
    assert result.statement.paramstyle == paramstyle
    runtime.assert_not_called()


def test_runtime_source_and_dialect_are_refreshed_for_each_compilation(runtime):
    runtime.side_effect = [context(), context(data_source={"uid": OTHER_UID}, dialect="sqlite", paramstyle="qmark")]
    first = compile_sqlalchemy_statement(statement(), operation="select")
    second = compile_sqlalchemy_statement(statement(), operation="select")
    assert (first.data_source_uid, first.dialect) == (SOURCE_UID, "postgresql")
    assert (second.data_source_uid, second.dialect) == (OTHER_UID, "sqlite")


def test_session_source_uses_the_same_validation(runtime):
    from metatables.models.data_source import get_session_data_source

    assert get_session_data_source().uid == SOURCE_UID
    runtime.return_value = context(data_source={})
    with pytest.raises(DataSourceResolutionError, match="valid UID"):
        get_session_data_source()


@pytest.mark.parametrize("source", [None, {}, {"uid": None}, {"uid": ""}])
def test_api_runtime_response_validates_source_before_returning(monkeypatch, source):
    import json

    from mainsequence.client import utils
    from requests import Response

    from metatables.client.endpoint import ApiEndpoint, api_endpoint_scope
    from metatables.client.runtime_context import get_runtime_context
    from metatables.models.base import _MetaTablesBaseObjectOrm

    response = Response()
    response.status_code = 200
    response._content = json.dumps(context(data_source=source).model_dump()).encode()
    monkeypatch.setattr(utils, "make_request", lambda **kw: response)
    monkeypatch.setattr(_MetaTablesBaseObjectOrm, "build_session", classmethod(lambda cls: object()))
    with api_endpoint_scope(ApiEndpoint("https://runtime.test")):
        with pytest.raises(DataSourceResolutionError, match="DataSource"):
            get_runtime_context()


def answer_runtime_context(monkeypatch, *statuses):
    """Answer each runtime-context GET with the next status on a fake clock."""
    import json

    from mainsequence.client import utils
    from requests import Response

    import metatables.client.runtime_context as runtime_context
    from metatables.models.base import _MetaTablesBaseObjectOrm

    now, sent = [0.0], []

    def request(**kwargs):
        status = statuses[min(len(sent), len(statuses) - 1)]
        sent.append(now[0])
        response = Response()
        response.status_code = status
        body = context().model_dump() if status == 200 else {"detail": "Caller authentication is unavailable."}
        response._content = json.dumps(body).encode()
        return response

    def sleep(delay):
        now[0] += delay

    monkeypatch.setattr(utils, "make_request", request)
    monkeypatch.setattr(_MetaTablesBaseObjectOrm, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(runtime_context.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(runtime_context.time, "sleep", sleep)
    return sent


@pytest.mark.parametrize("status", [502, 503, 504])
def test_runtime_context_waits_out_an_unavailable_api(monkeypatch, status):
    from metatables.client.endpoint import ApiEndpoint, api_endpoint_scope
    from metatables.client.runtime_context import get_runtime_context

    sent = answer_runtime_context(monkeypatch, status, status, 200)
    with api_endpoint_scope(ApiEndpoint("https://runtime.test")):
        assert get_runtime_context().data_source["uid"] == SOURCE_UID
    assert sent == [0.0, 0.5, 1.5]


@pytest.mark.parametrize("budget", [None, 300.0])
def test_runtime_context_reports_the_last_unavailable_answer_within_its_budget(monkeypatch, budget):
    from mainsequence.client.exceptions import ServerError

    from metatables.client.endpoint import ApiEndpoint, api_endpoint_scope
    from metatables.client.runtime_context import get_runtime_context

    sent = answer_runtime_context(monkeypatch, 503)
    with api_endpoint_scope(ApiEndpoint("https://runtime.test"), discovery_timeout=budget):
        with pytest.raises(ServerError, match="Caller authentication is unavailable"):
            get_runtime_context()
    # Migrations get five minutes, every other call the 30 s discovery budget.
    limit = budget or 30.0
    assert limit - 5 <= sent[-1] < limit


def test_runtime_context_does_not_retry_other_server_errors(monkeypatch):
    from mainsequence.client.exceptions import ServerError

    from metatables.client.endpoint import ApiEndpoint, api_endpoint_scope
    from metatables.client.runtime_context import get_runtime_context

    sent = answer_runtime_context(monkeypatch, 500)
    with api_endpoint_scope(ApiEndpoint("https://runtime.test")):
        with pytest.raises(ServerError):
            get_runtime_context()
    assert sent == [0.0]

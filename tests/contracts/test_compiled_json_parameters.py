"""A JSON parameter is typed, so PostgreSQL binds a list as JSON, not an array (MetaTables #111)."""

import json
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from psycopg.adapt import PyFormat, Transformer
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB

from metatables.api.app.error_logging import log_translated
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.restricted_sql import parameters_for
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

UID = "00000000-0000-0000-0000-000000000001"
run = Table(
    "run", MetaData(),
    Column("id", Integer, primary_key=True),
    Column("steps", JSON),
    Column("tags", JSONB),
    Column("request", JSON),
    Column("name", String),
    Column("json_on_postgresql", String().with_variant(JSONB(), "postgresql")),
)
VALUES = dict(id=1, steps=[{"key": "a", "status": "running"}], tags=["a", "b"], request={"x": 1})


def compile(statement, dialect="postgresql", operation="insert"):
    return compile_sqlalchemy_statement(
        statement, operation=operation, data_source_uid=UID, dialect=dialect
    ).statement


def test_postgresql_binds_json_lists_as_json():
    statement = compile(insert(run).values(**VALUES, json_on_postgresql=[], name="n"))
    assert statement.parameter_types == dict.fromkeys(
        ["steps", "tags", "request", "json_on_postgresql"], "json"
    )
    bound = parameters_for(statement.parameters, statement.parameter_types, "postgresql")
    dumped = {
        name: Transformer().get_dumper(value, PyFormat.AUTO).dump(value)
        for name, value in bound.items() if name != "id"
    }
    assert json.loads(dumped.pop("steps")) == VALUES["steps"]
    assert json.loads(dumped.pop("tags")) == ["a", "b"]
    # An empty list stays a JSON array instead of becoming the PostgreSQL array "{}".
    assert json.loads(dumped.pop("json_on_postgresql")) == []
    assert json.loads(dumped.pop("request")) == {"x": 1}


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "mssql"])
def test_other_dialects_send_json_text(dialect):
    statement = compile(insert(run).values(**VALUES), dialect)
    parameters = statement.parameters
    if isinstance(parameters, list):
        assert set(statement.parameter_types.values()) == {"json"}
        parameters = dict(zip(["id", "steps", "tags", "request"], parameters))
    else:
        assert statement.parameter_types == dict.fromkeys(["steps", "tags", "request"], "json")
    bound = parameters_for(parameters, None, dialect)
    assert json.loads(bound["steps"]) == VALUES["steps"]
    assert json.loads(bound["tags"]) == ["a", "b"]


def test_json_operator_arguments_keep_their_own_types():
    """Keys and paths into a JSON column are text, not JSON values."""
    for condition in (
        run.c.tags.has_key("a"),
        run.c.tags["key"].astext == "a",
        run.c.steps["key"].as_string() == "a",
    ):
        assert not compile(select(run.c.id).where(condition), operation="select").parameter_types
    contains = compile(select(run.c.id).where(run.c.tags.contains(["a"])), operation="select")
    assert list(contains.parameter_types.values()) == ["json"]
    changed = compile(update(run).where(run.c.id == 1).values(steps=["a"]), operation="update")
    assert changed.parameter_types == {"steps": "json"}


def test_a_refused_statement_logs_its_code_and_database_message(caplog):
    request = SimpleNamespace(method="POST", url=SimpleNamespace(path="/meta-tables/execute-operation/"))
    cause = SQLExecutionError("invalid input syntax for type json", code="compiled_sql_database_error")
    try:
        raise HTTPException(400, {"code": cause.code, "detail": cause.detail}) from cause
    except HTTPException as error:
        with caplog.at_level(logging.WARNING, logger="metatables.api"):
            log_translated(request, error, 400)
    assert caplog.records[-1].getMessage() == (
        "POST /meta-tables/execute-operation/ -> 400 HTTPException "
        "compiled_sql_database_error: invalid input syntax for type json"
    )

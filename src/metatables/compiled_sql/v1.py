from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.dialects import postgresql, sqlite

from metatables.dtype_codec import DATE, TIMESTAMP_TZ, sqlalchemy_type_to_token
from metatables.models import (
    COMPILED_SQL_V1,
    MetaTableCompiledSQLDialect,
    MetaTableCompiledSQLOperation,
    MetaTableCompiledSQLParamstyle,
    MetaTableOperation,
    MetaTableOperationLimits,
    MetaTableOperationScope,
    MetaTableOperationScopeTable,
    MetaTableStatementPayload,
)


def build_operation(
    *,
    operation: MetaTableOperation,
    sql: str,
    parameters: Mapping[str, Any] | Sequence[Any] | None = None,
    parameter_types: Mapping[str, str] | None = None,
    scope: MetaTableOperationScope | Mapping[str, Any],
    dialect: MetaTableCompiledSQLDialect = "postgresql",
    paramstyle: MetaTableCompiledSQLParamstyle = "pyformat",
    limits: MetaTableOperationLimits | Mapping[str, Any] | None = None,
) -> MetaTableCompiledSQLOperation:
    """
    Build and validate the MetaTables API compiled-sql.v1 operation contract.

    This is the client-side protocol object. It is intentionally plain SQL plus
    bound parameters and declared MetaTable scope, not a serialized SQLAlchemy
    object. The execution data source is optional because the backend can derive
    it from the scoped MetaTables.
    """

    if parameters is None:
        statement_parameters: dict[str, Any] | list[Any] = {}
    elif isinstance(parameters, Mapping):
        statement_parameters = dict(parameters)
    else:
        statement_parameters = list(parameters)

    return MetaTableCompiledSQLOperation(
        operation=operation,
        version=COMPILED_SQL_V1,
        dialect=dialect,
        statement=MetaTableStatementPayload(
            sql=sql,
            parameters=statement_parameters,
            parameter_types=dict(parameter_types) if parameter_types is not None else None,
            paramstyle=paramstyle,
        ),
        scope=(
            scope
            if isinstance(scope, MetaTableOperationScope)
            else MetaTableOperationScope(**scope)
        ),
        limits=(
            limits
            if limits is None or isinstance(limits, MetaTableOperationLimits)
            else MetaTableOperationLimits(**limits)
        ),
    )


def compile_sqlalchemy_statement(
    statement: Any,
    *,
    operation: MetaTableOperation,
    data_source_uid: str | None = None,
    scope_tables: Sequence[MetaTableOperationScopeTable | Mapping[str, Any]],
    limits: MetaTableOperationLimits | Mapping[str, Any] | None = None,
    dialect: MetaTableCompiledSQLDialect | None = None,
    paramstyle: MetaTableCompiledSQLParamstyle | None = None,
    compile_kwargs: Mapping[str, Any] | None = None,
) -> MetaTableCompiledSQLOperation:
    """
    Compile a SQLAlchemy/Core statement into the MetaTables API compiled-sql.v1 payload.

    ``data_source_uid`` optionally selects the canonical DataSource connection.
    If it is omitted, the backend derives the connection from ``scope_tables``
    and rejects a scope that spans multiple data sources. ``scope_tables`` is
    also the declared MetaTable permission scope for the operation.
    """

    if dialect is None:
        from metatables.runtime_context import get_runtime_context
        runtime = get_runtime_context()
        dialect = runtime.dialect
    expected_paramstyle = "named" if dialect == "sqlite" else "pyformat"
    paramstyle = paramstyle or expected_paramstyle
    if dialect not in {"postgresql", "sqlite"} or paramstyle != expected_paramstyle:
        raise ValueError("Compiled SQL dialect and paramstyle do not match.")

    resolved_compile_kwargs = {"render_postcompile": True}
    if compile_kwargs:
        resolved_compile_kwargs.update(dict(compile_kwargs))

    compiled = statement.compile(
        dialect=(sqlite if dialect == "sqlite" else postgresql).dialect(paramstyle=paramstyle),
        **({"schema_translate_map": {"public": "main"}, "render_schema_translate": True} if dialect == "sqlite" else {}),
        compile_kwargs=resolved_compile_kwargs,
    )
    parameter_types = _compiled_sqlalchemy_parameter_types(compiled)
    parameters = dict(compiled.params)
    if dialect == "sqlite":
        from datetime import datetime, timezone
        for name, processor in compiled._bind_processors.items():
            if name in parameters:
                value = parameters[name]
                if isinstance(value, datetime):
                    if value.tzinfo is None:
                        raise ValueError("SQLite timestamps require a UTC offset.")
                    value = value.astimezone(timezone.utc)
                parameters[name] = value if isinstance(value, datetime) else processor(value)

    scope = MetaTableOperationScope(
        data_source_uid=data_source_uid,
        tables=[
            (
                table
                if isinstance(table, MetaTableOperationScopeTable)
                else MetaTableOperationScopeTable(**table)
            )
            for table in scope_tables
        ]
    )
    return build_operation(
        operation=operation,
        sql=str(compiled),
        parameters=parameters,
        parameter_types=parameter_types,
        scope=scope,
        dialect=dialect,
        paramstyle=paramstyle,
        limits=limits,
    )


def _compiled_sqlalchemy_parameter_types(compiled: Any) -> dict[str, str]:
    parameter_types: dict[str, str] = {}
    bind_names = getattr(compiled, "bind_names", {}) or {}
    parameters = getattr(compiled, "params", {}) or {}
    for bind_parameter, rendered_name in bind_names.items():
        column_type = getattr(bind_parameter, "type", None)
        if column_type is None:
            continue
        token = sqlalchemy_type_to_token(column_type, remote=True)
        if token in {DATE, TIMESTAMP_TZ}:
            for parameter_name in _rendered_sqlalchemy_parameter_names(
                rendered_name,
                parameters,
            ):
                parameter_types[parameter_name] = token
    return parameter_types


def _rendered_sqlalchemy_parameter_names(
    rendered_name: Any,
    parameters: Mapping[str, Any],
) -> list[str]:
    rendered_name = str(rendered_name)
    if rendered_name in parameters:
        return [rendered_name]

    expanded_prefix = f"{rendered_name}_"
    return [
        str(parameter_name)
        for parameter_name in parameters
        if str(parameter_name).startswith(expanded_prefix)
    ]


__all__ = [
    "build_operation",
    "compile_sqlalchemy_statement",
]


def dialect_insert(table, *, dialect=None):
    """Build an insert/upsert for the effective API dialect."""
    if dialect is None:
        from metatables.runtime_context import get_runtime_context
        dialect = get_runtime_context().dialect
    if dialect not in {"postgresql", "sqlite"}:
        raise ValueError("Unsupported SQL dialect")
    return (sqlite if dialect == "sqlite" else postgresql).insert(table)

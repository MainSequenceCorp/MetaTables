from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite

_DIALECTS = {"postgresql": (postgresql, "pyformat"), "sqlite": (sqlite, "named"),
             "mysql": (mysql, "pyformat"), "mssql": (mssql, "qmark")}

from metatables.dtype_codec import DATE, TIMESTAMP_TZ, sqlalchemy_type_to_token
from metatables.endpoint import pin_api_endpoint
from metatables.models import (
    COMPILED_SQL_V1,
    MetaTableCompiledSQLDialect,
    MetaTableCompiledSQLOperation,
    MetaTableCompiledSQLParamstyle,
    MetaTableOperation,
    MetaTableOperationLimits,
    MetaTableStatementPayload,
)
from metatables.runtime_contract import DataSourceResolutionError


def build_operation(
    *,
    operation: MetaTableOperation,
    sql: str,
    parameters: Mapping[str, Any] | Sequence[Any] | None = None,
    parameter_types: Mapping[str, str] | None = None,
    data_source_uid: str,
    dialect: MetaTableCompiledSQLDialect = "postgresql",
    paramstyle: MetaTableCompiledSQLParamstyle = "pyformat",
    limits: MetaTableOperationLimits | Mapping[str, Any] | None = None,
) -> MetaTableCompiledSQLOperation:
    """Build bound SQL for one DataSource; the database enforces table grants."""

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
        data_source_uid=data_source_uid,
        limits=(
            limits
            if limits is None or isinstance(limits, MetaTableOperationLimits)
            else MetaTableOperationLimits(**limits)
        ),
    )


@pin_api_endpoint
def compile_sqlalchemy_statement(
    statement: Any,
    *,
    operation: MetaTableOperation,
    data_source_uid: str | None = None,
    limits: MetaTableOperationLimits | Mapping[str, Any] | None = None,
    dialect: MetaTableCompiledSQLDialect | None = None,
    paramstyle: MetaTableCompiledSQLParamstyle | None = None,
    compile_kwargs: Mapping[str, Any] | None = None,
) -> MetaTableCompiledSQLOperation:
    """Compile SQLAlchemy SQL for the selected runtime DataSource."""
    runtime = None
    if data_source_uid is None or dialect is None:
        from metatables.runtime_context import get_runtime_context
        runtime = get_runtime_context()
        runtime_uid = runtime.require_data_source_uid()
        runtime_dialect, runtime_paramstyle = runtime.require_sql_dialect()
        if data_source_uid is not None and str(data_source_uid) != runtime_uid:
            raise DataSourceResolutionError(
                "The requested DataSource differs from the API runtime. "
                "Its SQL dialect cannot be inferred from the runtime source. "
                "Use registered-table reads for another source, or supply its dialect for offline compilation."
            )
        if dialect is not None and dialect != runtime_dialect:
            raise DataSourceResolutionError("The requested SQL dialect differs from the API runtime DataSource.")
        data_source_uid = runtime_uid
        dialect = runtime_dialect
        paramstyle = paramstyle or runtime_paramstyle
    if dialect not in _DIALECTS:
        raise ValueError("Unsupported SQL dialect")
    module, expected_paramstyle = _DIALECTS[dialect]
    paramstyle = paramstyle or expected_paramstyle
    if paramstyle != expected_paramstyle:
        raise ValueError("Compiled SQL dialect and paramstyle do not match.")

    resolved_compile_kwargs = {"render_postcompile": True}
    if compile_kwargs:
        resolved_compile_kwargs.update(dict(compile_kwargs))

    if dialect == "postgresql":
        from sqlalchemy import Uuid, literal_column
        from sqlalchemy.sql.dml import Insert
        if isinstance(statement, Insert) and statement._values:
            defaults = {}
            for key, value in statement._values.items():
                column = statement.table.c[str(key)] if isinstance(key, str) else key
                if (column.primary_key and isinstance(column.type, Uuid)
                        and getattr(value, "value", object()) is None):
                    defaults[key] = literal_column("DEFAULT")
            if defaults:
                statement = statement.values(defaults)

    compiled = statement.compile(
        dialect=module.dialect(paramstyle=paramstyle),
        **({"schema_translate_map": {"public": "main"}, "render_schema_translate": True} if dialect == "sqlite" else {"schema_translate_map": {"public": "dbo"}, "render_schema_translate": True} if dialect == "mssql" else {}),
        compile_kwargs=resolved_compile_kwargs,
    )
    parameter_types = _compiled_sqlalchemy_parameter_types(compiled)
    parameters = dict(compiled.params)
    # Values bound to an EncryptedString leave the process encrypted on every dialect (ADR 0025).
    from metatables.encryption import EncryptedString
    for name, bind in getattr(compiled, "binds", {}).items():
        if isinstance(bind.type, EncryptedString) and name in parameters:
            parameters[name] = bind.type.process_bind_param(parameters[name], compiled.dialect)
    if dialect in {"sqlite", "mysql", "mssql"}:
        from datetime import datetime, timezone
        for name, processor in compiled._bind_processors.items():
            if name in parameters:
                value = parameters[name]
                if isinstance(value, datetime):
                    if value.tzinfo is None:
                        raise ValueError("Timestamps require a UTC offset.")
                    value = value.astimezone(timezone.utc)
                parameters[name] = value if isinstance(value, datetime) else processor(value)

    if paramstyle == "qmark":
        order = compiled.positiontup or []
        parameters = [parameters[name] for name in order]
        parameter_types = {str(i): parameter_types[name] for i, name in enumerate(order) if name in parameter_types}

    return build_operation(
        operation=operation,
        sql=str(compiled),
        parameters=parameters,
        parameter_types=parameter_types,
        data_source_uid=data_source_uid,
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
    if dialect not in _DIALECTS:
        raise ValueError("Unsupported SQL dialect")
    if dialect == "mssql":
        from sqlalchemy import insert
        return insert(table)
    return _DIALECTS[dialect][0].insert(table)


def dialect_upsert(table, values, *, key_columns, update_columns=None, dialect=None):
    """One-row upsert with explicit conflict identity for every supported dialect.

    Keys must identify a physical primary/unique key. MySQL additionally requires
    every other unique constraint to identify the same row. The API still admits
    the generated statement through its ordinary governed SQL path.
    """
    if dialect is None:
        from metatables.runtime_context import get_runtime_context
        dialect = get_runtime_context().dialect
    values = dict(values)
    keys = tuple(key_columns)
    updates = tuple(update_columns) if update_columns is not None else tuple(n for n in values if n not in keys)
    if not keys or not updates or not set(keys + updates) <= set(values) or set(keys) & set(updates):
        raise ValueError('Upsert requires supplied key columns and separate update columns')
    if dialect == 'mssql':
        from .mssql import Upsert
        return Upsert(table, values, keys, updates)
    statement = dialect_insert(table, dialect=dialect).values(**values)
    if dialect == 'mysql':
        return statement.on_duplicate_key_update(**{name: statement.inserted[name] for name in updates})
    return statement.on_conflict_do_update(index_elements=[table.c[name] for name in keys],
        set_={name: statement.excluded[name] for name in updates})


__all__ += ['dialect_insert', 'dialect_upsert']

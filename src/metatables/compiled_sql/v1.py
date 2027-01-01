from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite

# SQLite binds by position: it numbers each named parameter by searching the names before
# it, so preparing a statement takes time quadratic in its values, and CPython's sqlite3
# searches again to bind them. Plain ``?`` takes the next number (MetaTables #121).
_DIALECTS = {"postgresql": (postgresql, "pyformat"), "sqlite": (sqlite, "qmark"),
             "mysql": (mysql, "pyformat"), "mssql": (mssql, "qmark")}

from metatables.client.endpoint import pin_api_endpoint
from metatables.contracts.runtime import DataSourceResolutionError
from metatables.models.dtype_codec import DATE, JSON, TIMESTAMP_TZ, sqlalchemy_type_to_token
from metatables.models.payloads import (
    COMPILED_SQL_V1,
    MAX_META_TABLE_TRANSACTION_STATEMENTS,
    MetaTableCompiledSQLDialect,
    MetaTableCompiledSQLOperation,
    MetaTableCompiledSQLParamstyle,
    MetaTableCompiledSQLTransaction,
    MetaTableOperation,
    MetaTableOperationLimits,
    MetaTableStatementPayload,
    MetaTableTransactionStatement,
    MetaTableWriteOperation,
)


def build_operation(
    *,
    operation: MetaTableOperation,
    sql: str,
    parameters: Mapping[str, Any] | Sequence[Any] | None = None,
    parameter_types: Mapping[str, str] | None = None,
    result_types: Mapping[str, str] | None = None,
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
            result_types=dict(result_types) if result_types else None,
            paramstyle=paramstyle,
        ),
        data_source_uid=data_source_uid,
        limits=(
            limits
            if limits is None or isinstance(limits, MetaTableOperationLimits)
            else MetaTableOperationLimits(**limits)
        ),
    )


# Engines whose drivers report the API's transaction after each statement (ADR 0026).
_STATEMENT_LIST_DIALECTS = {"postgresql", "sqlite"}
_DIALECT_NAMES = {"sqlite": "SQLite", "mysql": "MySQL", "mssql": "SQL Server"}


@dataclass(frozen=True)
class GuardedStatement:
    """A statement of ``compile_sqlalchemy_statements`` with a row expectation or a label.

    ``expect_rows`` is an exact count (an ``int``) or ``"at_least_one"``. The count is
    the statement's result rows, or the rows it changed when it returns none. When a
    statement misses it, the API rolls back the whole transaction and the client raises
    ``MetaTableTransactionGuardError`` naming the statement's index and ``label``.
    """

    statement: Any
    expect_rows: int | Literal["at_least_one"] | None = None
    label: str | None = None


def _resolve_target(data_source_uid, dialect, paramstyle):
    """The DataSource, dialect and paramstyle: from the runtime, or offline when both given."""
    if data_source_uid is None or dialect is None:
        from metatables.client.runtime_context import get_runtime_context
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
    expected_paramstyle = _DIALECTS[dialect][1]
    paramstyle = paramstyle or expected_paramstyle
    if paramstyle != expected_paramstyle:
        raise ValueError("Compiled SQL dialect and paramstyle do not match.")
    return data_source_uid, dialect, paramstyle


def _refuse_data_modifying_ctes(statement: Any, dialect: str) -> None:
    """Only PostgreSQL runs INSERT, UPDATE or DELETE inside WITH; fail before sending it.

    Reads the SQLAlchemy object, every CTE it contains at any depth; never the SQL text.
    """
    if dialect == "postgresql":
        return
    from sqlalchemy.sql import visitors
    from sqlalchemy.sql.dml import UpdateBase
    from sqlalchemy.sql.selectable import CTE

    for element in visitors.iterate(statement):
        if isinstance(element, CTE) and isinstance(element.element, UpdateBase):
            kind = type(element.element).__name__.upper()
            name = element.name if isinstance(element.name, str) else "anonymous"
            advice = (
                " Compile the steps as separate statements with compile_sqlalchemy_statements"
                "([...]) and run them in one transaction with MetaTable.execute_transaction(...)."
                if dialect in _STATEMENT_LIST_DIALECTS
                else ""
            )
            raise ValueError(
                f"{_DIALECT_NAMES[dialect]} runs only SELECT inside WITH, but the CTE "
                f"{name!r} wraps {'an' if kind[0] in 'AEIOU' else 'a'} {kind}.{advice}"
            )


def _sqlalchemy_dialect(dialect: str, **options: Any) -> Any:
    if dialect == "sqlite":
        from .sqlite import SQLiteNamespaces

        return SQLiteNamespaces(**options)
    return _DIALECTS[dialect][0].dialect(**options)


def _compile(
    statement: Any,
    *,
    dialect: str,
    paramstyle: str,
    compile_kwargs: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any] | list[Any], dict[str, str], dict[str, str]]:
    _refuse_data_modifying_ctes(statement, dialect)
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
        dialect=_sqlalchemy_dialect(dialect, paramstyle=paramstyle),
        **({"schema_translate_map": {"public": "dbo"}, "render_schema_translate": True} if dialect == "mssql" else {}),
        compile_kwargs=resolved_compile_kwargs,
    )
    parameter_types = _compiled_sqlalchemy_parameter_types(compiled)
    parameters = dict(compiled.params)
    # render_postcompile renames each IN value: uid_1 becomes uid_1_1, uid_1_2, ...
    # SQLAlchemy's expanded state names them and their processors (MetaTables #100).
    expanded = compiled.construct_expanded_state()
    bind_types = dict(_rendered_bind_types(compiled, expanded.parameter_expansion))
    # Values bound to an EncryptedString leave the process encrypted on every dialect (ADR 0025).
    from metatables.models.encryption import EncryptedString
    for name, bind_type in bind_types.items():
        if isinstance(bind_type, EncryptedString) and name in parameters:
            parameters[name] = bind_type.process_bind_param(parameters[name], compiled.dialect)
    if dialect in {"sqlite", "mysql", "mssql"}:
        from datetime import datetime, timezone
        processors = {**compiled._bind_processors, **expanded.processors}
        for name, processor in processors.items():
            if name in parameters:
                value = parameters[name]
                if isinstance(value, datetime):
                    if value.tzinfo is None:
                        raise ValueError("Timestamps require a UTC offset.")
                    value = value.astimezone(timezone.utc)
                elif isinstance(value, str) and _binds_uuid_objects(bind_types.get(name)):
                    value = _uuid_from_text(name, value)
                parameters[name] = value if isinstance(value, datetime) else processor(value)

    if paramstyle == "qmark":
        order = compiled.positiontup or []
        parameters = [parameters[name] for name in order]
        parameter_types = {str(i): parameter_types[name] for i, name in enumerate(order) if name in parameter_types}
    return str(compiled), parameters, parameter_types, _compiled_result_types(compiled)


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
    data_source_uid, dialect, paramstyle = _resolve_target(data_source_uid, dialect, paramstyle)
    sql, parameters, parameter_types, result_types = _compile(
        statement, dialect=dialect, paramstyle=paramstyle, compile_kwargs=compile_kwargs
    )
    return build_operation(
        operation=operation,
        sql=sql,
        parameters=parameters,
        parameter_types=parameter_types,
        result_types=result_types,
        data_source_uid=data_source_uid,
        dialect=dialect,
        paramstyle=paramstyle,
        limits=limits,
    )


@pin_api_endpoint
def compile_sqlalchemy_statements(
    statements: Iterable[Any],
    *,
    operation: MetaTableWriteOperation,
    data_source_uid: str | None = None,
    limits: MetaTableOperationLimits | Mapping[str, Any] | None = None,
    dialect: MetaTableCompiledSQLDialect | None = None,
    paramstyle: MetaTableCompiledSQLParamstyle | None = None,
    compile_kwargs: Mapping[str, Any] | None = None,
) -> MetaTableCompiledSQLTransaction:
    """Compile SQLAlchemy statements that run in order in one transaction.

    Each item is a SQLAlchemy statement or a ``GuardedStatement`` that adds a row
    expectation and a label. The DataSource, dialect and paramstyle resolve as in
    ``compile_sqlalchemy_statement``. Run the result with
    ``MetaTable.execute_transaction``: the API commits after the last statement and
    rolls back all of them on any error or missed expectation. Write operations only,
    at most 32 statements, PostgreSQL and SQLite only (ADR 0026).
    """
    if operation not in {"insert", "update", "delete", "upsert"}:
        raise ValueError("A statement list is a write; run reads with compile_sqlalchemy_statement.")
    steps = [
        item if isinstance(item, GuardedStatement) else GuardedStatement(item) for item in statements
    ]
    if not 1 <= len(steps) <= MAX_META_TABLE_TRANSACTION_STATEMENTS:
        raise ValueError(
            f"A statement list has 1 to {MAX_META_TABLE_TRANSACTION_STATEMENTS} statements; "
            f"got {len(steps)}."
        )
    data_source_uid, dialect, paramstyle = _resolve_target(data_source_uid, dialect, paramstyle)
    if dialect not in _STATEMENT_LIST_DIALECTS:
        raise ValueError(
            f"Statement lists run on PostgreSQL and SQLite DataSources only, not {_DIALECT_NAMES[dialect]}."
        )
    compiled = []
    for step in steps:
        sql, parameters, parameter_types, result_types = _compile(
            step.statement, dialect=dialect, paramstyle=paramstyle, compile_kwargs=compile_kwargs
        )
        compiled.append(MetaTableTransactionStatement(
            sql=sql,
            parameters=parameters,
            parameter_types=parameter_types or None,
            result_types=result_types or None,
            paramstyle=paramstyle,
            expect_rows=step.expect_rows,
            label=step.label,
        ))
    return MetaTableCompiledSQLTransaction(
        operation=operation,
        version=COMPILED_SQL_V1,
        dialect=dialect,
        statements=compiled,
        data_source_uid=data_source_uid,
        limits=(
            limits
            if limits is None or isinstance(limits, MetaTableOperationLimits)
            else MetaTableOperationLimits(**limits)
        ),
    )


def _binds_uuid_objects(bind_type: Any) -> bool:
    """A plain ``Uuid(as_uuid=True)``, whose SQLite and MySQL processor needs ``uuid.UUID``."""
    from sqlalchemy import Uuid

    return isinstance(bind_type, Uuid) and bool(bind_type.as_uuid)


def _uuid_from_text(name: str, value: str):
    """Accept a UUID written as text, as PostgreSQL does (MetaTables #101)."""
    from uuid import UUID

    try:
        return UUID(value)
    except ValueError:
        raise ValueError(
            f"Parameter {name!r} binds a Uuid column, but {value!r} is not a UUID."
        ) from None


def _compiled_result_types(compiled: Any) -> dict[str, str]:
    """The statement's ``Uuid`` result columns, by the name the database returns (ADR 0027).

    SQLite and MySQL store a ``Uuid`` as 32 hex characters and return that text, while
    PostgreSQL returns a uuid that the API renders dashed. The API renders the columns
    named here dashed on every engine. Only declared types decide; the text never does.
    The type is the one the dialect runs: a TypeDecorator over ``Uuid`` counts, and a
    ``with_variant`` counts on the dialects where its variant is a ``Uuid``.
    """
    from sqlalchemy import Uuid

    # The rendered result names (uid_1 for a second uid, max_1 for an unlabeled max()),
    # in the order the database returns them. SQLAlchemy offers no public accessor for
    # either the names or a type's dialect implementation.
    return {
        entry.keyname: "uuid"
        for entry in compiled._result_columns or ()
        if isinstance(entry.type._unwrapped_dialect_impl(compiled.dialect), Uuid)
    }


def _rendered_bind_types(compiled: Any, expansion: Mapping[str, Sequence[str]]):
    """Each rendered parameter's name with its bind's type, expanded IN values included.

    A tuple IN expands row by row, one parameter per element, each with its element's type.
    """
    from sqlalchemy.sql.sqltypes import TupleType

    for bind, name in compiled.bind_names.items():
        if name not in expansion:
            yield name, bind.type
            continue
        types = bind.type.types if isinstance(bind.type, TupleType) else (bind.type,)
        for index, rendered in enumerate(expansion[name]):
            yield rendered, types[index % len(types)]


def _compiled_sqlalchemy_parameter_types(compiled: Any) -> dict[str, str]:
    """Types the API needs to bind a parameter: dates, timestamps and JSON.

    A JSON parameter is typed so the API binds a list as JSON, not as a PostgreSQL
    array (MetaTables #111). The type is the one the dialect runs, as for result types.
    """
    from sqlalchemy.types import JSON as SQLAlchemyJSON

    parameter_types: dict[str, str] = {}
    bind_names = getattr(compiled, "bind_names", {}) or {}
    parameters = getattr(compiled, "params", {}) or {}
    for bind_parameter, rendered_name in bind_names.items():
        column_type = getattr(bind_parameter, "type", None)
        if column_type is None:
            continue
        if isinstance(column_type._unwrapped_dialect_impl(compiled.dialect), SQLAlchemyJSON):
            token = JSON
        else:
            token = sqlalchemy_type_to_token(column_type, remote=True)
            if token not in {DATE, TIMESTAMP_TZ}:
                continue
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
    "GuardedStatement",
    "build_operation",
    "compile_sqlalchemy_statement",
    "compile_sqlalchemy_statements",
]


def sql_name(model_or_table: Any, *, dialect: str | None = None) -> str:
    """A table's name for hand-written SQL: ``ledger.account``, or ``"ledger__account"`` on SQLite."""
    from sqlalchemy import inspect

    if dialect is None:
        from metatables.client.runtime_context import get_runtime_context
        dialect = get_runtime_context().dialect
    if dialect not in _DIALECTS:
        raise ValueError("Unsupported SQL dialect")
    table = getattr(inspect(model_or_table), "local_table", model_or_table)
    if dialect == "sqlite":
        from metatables.contracts.namespaces import sqlite_table_name

        return _sqlalchemy_dialect(dialect).identifier_preparer.quote(
            sqlite_table_name(table.schema, table.name))
    return _sqlalchemy_dialect(dialect).identifier_preparer.format_table(table)


def dialect_insert(table, *, dialect=None):
    """Build an insert/upsert for the effective API dialect."""
    if dialect is None:
        from metatables.client.runtime_context import get_runtime_context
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
        from metatables.client.runtime_context import get_runtime_context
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


__all__ += ['dialect_insert', 'dialect_upsert', 'sql_name']

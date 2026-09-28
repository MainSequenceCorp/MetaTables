"""Single-statement execution with bound parameters.

The route authorizes the declared catalog scope; the selected database resolves
references inside the SQL. This is not a SQL sandbox.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from psycopg2.extras import Json, RealDictCursor

from api.backend.contracts.values import utc_timestamp
from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.sqlite_connection import affected_row_count, configure_cursor


class SQLExecutionError(ValueError):
    def __init__(self, detail='', *, code='invalid_sql', field=None, extra=None, **kwargs):
        self.code = code
        self.detail = detail or code
        super().__init__(self.detail)

def _strip_trailing_statement_semicolon(sql_text: str) -> str:
    stripped = sql_text.strip()
    return stripped[:-1].strip() if stripped.endswith(";") else stripped


POSTGRES_DOLLAR_QUOTE_START_RE = re.compile(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$")


def _consume_postgresql_quoted_string(sql_text: str, start: int, quote_char: str) -> int:
    i = start + 1
    length = len(sql_text)
    while i < length:
        if sql_text[i] == quote_char:
            if i + 1 < length and sql_text[i + 1] == quote_char:
                i += 2
                continue
            return i + 1
        i += 1
    return length


def _consume_postgresql_dollar_quote(sql_text: str, start: int) -> int:
    match = POSTGRES_DOLLAR_QUOTE_START_RE.match(sql_text, start)
    if not match:
        return start
    tag = match.group(0)
    end = sql_text.find(tag, match.end())
    if end == -1:
        return len(sql_text)
    return end + len(tag)


def _skip_sql_whitespace_and_comments(sql_text: str, start: int = 0) -> int:
    i = start
    length = len(sql_text)
    while i < length:
        if sql_text[i].isspace():
            i += 1
            continue
        if sql_text.startswith("--", i):
            newline = sql_text.find("\n", i + 2)
            if newline == -1:
                return length
            i = newline + 1
            continue
        if sql_text.startswith("/*", i):
            end = sql_text.find("*/", i + 2)
            if end == -1:
                return length
            i = end + 2
            continue
        return i
    return i


def _sql_has_non_comment_text_after(sql_text: str, start: int) -> bool:
    i = start
    length = len(sql_text)
    while i < length:
        i = _skip_sql_whitespace_and_comments(sql_text, i)
        if i >= length:
            return False
        if sql_text[i] == ";":
            i += 1
            continue
        return True
    return False


def _find_unquoted_statement_separator(sql_text: str) -> int | None:
    i = 0
    length = len(sql_text)
    while i < length:
        if sql_text.startswith("--", i):
            newline = sql_text.find("\n", i + 2)
            if newline == -1:
                return None
            i = newline + 1
            continue
        if sql_text.startswith("/*", i):
            end = sql_text.find("*/", i + 2)
            if end == -1:
                return None
            i = end + 2
            continue
        if sql_text[i] in {"'", '"'}:
            i = _consume_postgresql_quoted_string(sql_text, i, sql_text[i])
            continue
        if sql_text[i] == "$":
            dollar_quote_end = _consume_postgresql_dollar_quote(sql_text, i)
            if dollar_quote_end != i:
                i = dollar_quote_end
                continue
        if sql_text[i] == ";" and _sql_has_non_comment_text_after(sql_text, i + 1):
            return i
        i += 1
    return None


def _first_sql_keyword(sql_text: str) -> str:
    i = _skip_sql_whitespace_and_comments(sql_text)
    length = len(sql_text)
    if i >= length:
        return "unknown"
    if not (sql_text[i].isalpha() or sql_text[i] == "_"):
        return "unknown"
    start = i
    i += 1
    while i < length and (sql_text[i].isalnum() or sql_text[i] == "_"):
        i += 1
    return sql_text[start:i].lower()


def _statement_type_after_with(sql_text: str) -> str:
    i = _skip_sql_whitespace_and_comments(sql_text)
    if not sql_text[i : i + 4].lower() == "with":
        return "unknown"
    i += 4
    depth = 0
    length = len(sql_text)
    while i < length:
        if sql_text.startswith("--", i):
            newline = sql_text.find("\n", i + 2)
            if newline == -1:
                return "unknown"
            i = newline + 1
            continue
        if sql_text.startswith("/*", i):
            end = sql_text.find("*/", i + 2)
            if end == -1:
                return "unknown"
            i = end + 2
            continue
        if sql_text[i] in {"'", '"'}:
            i = _consume_postgresql_quoted_string(sql_text, i, sql_text[i])
            continue
        if sql_text[i] == "$":
            dollar_quote_end = _consume_postgresql_dollar_quote(sql_text, i)
            if dollar_quote_end != i:
                i = dollar_quote_end
                continue
        if sql_text[i] == "(":
            depth += 1
            i += 1
            continue
        if sql_text[i] == ")":
            depth = max(depth - 1, 0)
            i += 1
            continue
        if (
            depth == 0
            and (sql_text[i].isalpha() or sql_text[i] == "_")
            and (i == 0 or not (sql_text[i - 1].isalnum() or sql_text[i - 1] == "_"))
        ):
            start = i
            i += 1
            while i < length and (sql_text[i].isalnum() or sql_text[i] == "_"):
                i += 1
            keyword = sql_text[start:i].lower()
            if keyword in {"select", "insert", "update", "delete", "merge"}:
                return keyword
            continue
        i += 1
    return "unknown"


def _compiled_sql_statement_error_context(sql_text: str, **extra: Any) -> dict[str, Any]:
    return {
        "sql_length": len(sql_text),
        **extra,
    }


def _parse_single_statement(sql_text: str) -> str:
    separator_position = _find_unquoted_statement_separator(sql_text)
    if separator_position is not None:
        raise SQLExecutionError(
            "Compiled SQL operation must contain exactly one statement.",
            code="multiple_sql_statements",
            field="statement.sql",
            extra=_compiled_sql_statement_error_context(
                sql_text,
                statement_separator_position=separator_position,
            ),
        )
    if _first_sql_keyword(sql_text) == "unknown":
        raise SQLExecutionError(
            "Compiled SQL operation could not be parsed as a single statement.",
            code="invalid_sql_statement",
            field="statement.sql",
            extra=_compiled_sql_statement_error_context(sql_text),
        )
    return sql_text


def _statement_type(statement: str) -> str:
    statement_type = _first_sql_keyword(statement)
    if statement_type == "with":
        return _statement_type_after_with(statement)
    return statement_type



def _json_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    return value


def execute_postgresql_sql(*, source, sql_text, operation='select', parameters=None,
                           parameter_types=None, max_rows=1000, offset=0,
                           statement_timeout_ms=15000, raw_query=False):
    expected = {'select': 'select', 'insert': 'insert', 'upsert': 'insert',
                'update': 'update', 'delete': 'delete'}
    if operation not in expected:
        raise SQLExecutionError(code='unsupported_operation')
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise SQLExecutionError(code='invalid_sql_statement')
    statement = _parse_single_statement(_strip_trailing_statement_semicolon(sql_text))
    if (_statement_type(statement) not in {'select', 'explain'} if raw_query
        else _statement_type(statement) != expected[operation]):
        raise SQLExecutionError(code='operation_statement_mismatch')
    if type(max_rows) is not int or not 1 <= max_rows <= (14000 if raw_query else 10000):
        raise SQLExecutionError(code='invalid_max_rows')
    if type(offset) is not int or offset < 0 or (offset and operation != 'select'):
        raise SQLExecutionError(code='invalid_offset')
    if type(statement_timeout_ms) is not int or not 1 <= statement_timeout_ms <= 60000:
        raise SQLExecutionError(code='invalid_statement_timeout')
    parameters = {} if parameters is None else parameters
    if not isinstance(parameters, (Mapping, list, tuple)):
        raise SQLExecutionError(code='invalid_parameters')
    if isinstance(parameters, Mapping):
        parameters = dict(parameters)
        for key, kind in (parameter_types or {}).items():
            if key not in parameters:
                raise SQLExecutionError(code='unknown_parameter_type_names')
            kind = str(kind).lower()
            value = parameters[key]
            if kind in {'date', 'datetime', 'timestamp with time zone', 'timestamptz'}:
                if value is not None:
                    try:
                        value = (date.fromisoformat(value) if isinstance(value, str) else value) if kind == 'date' else utc_timestamp(value)
                    except ValueError:
                        raise SQLExecutionError(code='invalid_temporal_parameter') from None
                    parameters[key] = value
            elif kind not in {'json', 'jsonb'}:
                raise SQLExecutionError(code='unsupported_parameter_type')
        for key, value in parameters.items():
            if isinstance(value, (dict, list)) and (
                re.search(r'%\(' + re.escape(key) + r'\)s\s*::\s*jsonb?\b', statement, re.I)
                or re.search(r'CAST\s*\(\s*%\(' + re.escape(key) + r'\)s\s+AS\s+jsonb?\b', statement, re.I)
            ):
                parameters[key] = Json(value)
            elif isinstance(value, dict) and source.class_type != 'sqlite':
                raise SQLExecutionError(code='unsupported_compiled_sql_parameter_type')
    elif parameter_types:
        raise SQLExecutionError(code='invalid_parameter_types')
    access = 'read' if operation == 'select' else 'write'
    source.capabilities.require_operation(operation=f'compiled_sql_{operation}', access=access,
                                          capability='supports_readonly_sql' if raw_query else f'supports_compiled_{operation}')
    if operation == 'select' and not raw_query:
        statement = f'SELECT * FROM ({statement}) AS _mt_page LIMIT {max_rows + 1} OFFSET {offset}'
    with open_postgresql_connection(source, access=access, operation=f'compiled_sql_{operation}') as connection:
        try:
            connection.set_session(readonly=operation == 'select')
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=operation == 'select', statement_timeout_ms=statement_timeout_ms)
                cursor.execute(statement, parameters)
                row_count = cursor.rowcount
                rows = [_json_value(dict(row)) for row in cursor.fetchmany(max_rows + 1)] if cursor.description else []
            row_count = affected_row_count(connection, operation=operation, reported=row_count, fetched=rows)
            truncated = len(rows) > max_rows
        except DATABASE_ERRORS:
            connection.rollback()
            raise SQLExecutionError(code='compiled_sql_database_error') from None
        try:
            connection.commit()
        except DATABASE_ERRORS:
            raise SQLExecutionError(code='sql_commit_outcome_unknown') from None
    return {'ok': True, 'operation': operation, 'dialect': ('sqlite' if source.class_type == 'sqlite' else 'postgresql'), 'row_count': row_count,
            'rows': rows[:max_rows], 'truncated': truncated, 'max_rows': max_rows,
            'pagination': {'limit': max_rows, 'offset': offset, 'returned_count': min(len(rows), max_rows),
                           'has_more': truncated, 'next_offset': offset + max_rows if truncated else None}}


PYFORMAT_PARAMETER_RE = re.compile(r'%\((?P<name>[^)]+)\)s')

def _is_server_generated_uuid_primary_key(column, *, management_mode=None):
    return (bool(column.get('primary_key'))
            and str(column.get('data_type') or '').lower() == 'uuid'
            and (bool(column.get('server_default')) or management_mode == 'platform_managed'))

def _unquote_sql_identifier(value: str) -> str:
    normalized = value.strip()
    if normalized.startswith('"') and normalized.endswith('"'):
        return normalized[1:-1].replace('""', '"')
    return normalized

def _split_qualified_sql_identifier(value: str) -> list[str]:
    parts = []
    current = []
    in_quote = False
    idx = 0
    while idx < len(value):
        char = value[idx]
        if char == '"':
            current.append(char)
            if in_quote and idx + 1 < len(value) and value[idx + 1] == '"':
                current.append(value[idx + 1])
                idx += 2
                continue
            in_quote = not in_quote
        elif char == "." and not in_quote:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        idx += 1
    if current:
        parts.append("".join(current).strip())
    return [_unquote_sql_identifier(part) for part in parts if part]

def _find_insert_target_meta_table(
    *,
    sql_text: str,
    scoped_tables: list[Any],
) -> Any:
    match = re.search(
        r"\binsert\s+into\s+"
        r"(?P<table>(?:\"(?:\"\"|[^\"])+\"|[A-Za-z_][A-Za-z0-9_]*)"
        r"(?:\s*\.\s*(?:\"(?:\"\"|[^\"])+\"|[A-Za-z_][A-Za-z0-9_]*))?)",
        sql_text,
        re.IGNORECASE,
    )
    if not match:
        return None
    target_parts = _split_qualified_sql_identifier(match.group("table"))
    if not target_parts:
        return None
    target_table_name = target_parts[-1]
    for table in scoped_tables:
        if table.physical_table_name == target_table_name:
            return table
    return None

def _skip_pyformat_placeholder(text: str, idx: int) -> Optional[int]:
    if text.startswith("%(", idx):
        end_idx = text.find(")s", idx + 2)
        if end_idx != -1:
            return end_idx + 2
    return None

def _find_matching_parenthesis(text: str, open_idx: int) -> Optional[int]:
    depth = 0
    in_single_quote = False
    idx = open_idx
    while idx < len(text):
        skipped_idx = _skip_pyformat_placeholder(text, idx)
        if skipped_idx is not None:
            idx = skipped_idx
            continue
        char = text[idx]
        if char == "'":
            if in_single_quote and idx + 1 < len(text) and text[idx + 1] == "'":
                idx += 2
                continue
            in_single_quote = not in_single_quote
        elif not in_single_quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return idx
        idx += 1
    return None

def _split_top_level_csv(value: str) -> list[str]:
    items = []
    current = []
    depth = 0
    in_single_quote = False
    idx = 0
    while idx < len(value):
        skipped_idx = _skip_pyformat_placeholder(value, idx)
        if skipped_idx is not None:
            current.append(value[idx:skipped_idx])
            idx = skipped_idx
            continue
        char = value[idx]
        if char == "'":
            current.append(char)
            if in_single_quote and idx + 1 < len(value) and value[idx + 1] == "'":
                current.append(value[idx + 1])
                idx += 2
                continue
            in_single_quote = not in_single_quote
        elif not in_single_quote:
            if char == "(":
                depth += 1
                current.append(char)
            elif char == ")":
                depth -= 1
                current.append(char)
            elif char == "," and depth == 0:
                items.append("".join(current).strip())
                current = []
            else:
                current.append(char)
        else:
            current.append(char)
        idx += 1
    items.append("".join(current).strip())
    return items

def _insert_columns_and_values_span(
    sql_text: str,
) -> Optional[tuple[list[str], list[str], int, int]]:
    insert_match = re.search(r"\binsert\s+into\b", sql_text, re.IGNORECASE)
    if not insert_match:
        return None
    column_open_idx = sql_text.find("(", insert_match.end())
    if column_open_idx == -1:
        return None
    column_close_idx = _find_matching_parenthesis(sql_text, column_open_idx)
    if column_close_idx is None:
        return None
    values_match = re.search(
        r"\bvalues\s*\(",
        sql_text[column_close_idx:],
        re.IGNORECASE,
    )
    if not values_match:
        return None
    values_open_idx = column_close_idx + values_match.end() - 1
    values_close_idx = _find_matching_parenthesis(sql_text, values_open_idx)
    if values_close_idx is None:
        return None

    raw_columns = _split_top_level_csv(
        sql_text[column_open_idx + 1 : column_close_idx]
    )
    raw_values = _split_top_level_csv(
        sql_text[values_open_idx + 1 : values_close_idx]
    )
    if len(raw_columns) != len(raw_values):
        return None
    columns = [
        _split_qualified_sql_identifier(column)[-1]
        for column in raw_columns
        if _split_qualified_sql_identifier(column)
    ]
    if len(columns) != len(raw_columns):
        return None
    return columns, raw_values, values_open_idx, values_close_idx

def _is_direct_pyformat_parameter_expression(expression: str, parameter_name: str) -> bool:
    normalized = expression.strip()
    normalized = re.sub(
        r"::\s*[A-Za-z_][A-Za-z0-9_]*(?:\s*\([^)]*\))?",
        "",
        normalized,
    ).strip()
    return normalized == f"%({parameter_name})s"

def _normalize_server_generated_uuid_pk_defaults(
    *,
    sql_text: str,
    parameters: Mapping[str, Any],
    scoped_tables: list[Any],
) -> str:
    target_table = _find_insert_target_meta_table(
        sql_text=sql_text,
        scoped_tables=scoped_tables,
    )
    if target_table is None:
        return sql_text

    generated_columns = {
        column["name"]
        for column in (target_table.table_contract or {}).get("columns") or []
        if _is_server_generated_uuid_primary_key(
            column,
            management_mode=getattr(target_table, "management_mode", None),
        )
    }
    if not generated_columns:
        return sql_text

    parsed_insert = _insert_columns_and_values_span(sql_text)
    if parsed_insert is None:
        return sql_text
    columns, values, values_open_idx, values_close_idx = parsed_insert
    rewritten_values = list(values)
    rewritten = False
    for position, column_name in enumerate(columns):
        if column_name not in generated_columns:
            continue
        expression = values[position]
        parameter_names = PYFORMAT_PARAMETER_RE.findall(expression)
        if not parameter_names:
            continue
        if len(parameter_names) != 1:
            continue
        parameter_name = parameter_names[0]
        if parameters.get(parameter_name) is not None:
            continue
        if not _is_direct_pyformat_parameter_expression(expression, parameter_name):
            raise SQLExecutionError(
                "Could not safely normalize server-generated UUID primary key value.",
                code="server_generated_uuid_primary_key_normalization_failed",
                field="statement.sql",
                extra={
                    "column": column_name,
                    "parameter": parameter_name,
                },
            )
        rewritten_values[position] = "DEFAULT"
        rewritten = True

    if not rewritten:
        return sql_text
    return (
        sql_text[: values_open_idx + 1]
        + ", ".join(rewritten_values)
        + sql_text[values_close_idx:]
    )

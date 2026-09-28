"""Local backend port of Connections temporal operations.

These helpers are internal. HTTP callers must authorize catalog scope and resolve
current DataSource capabilities before calling them. See docs/operations/database_operations.md.
"""

from __future__ import annotations

import datetime
from typing import Any, Mapping, Optional

import pandas as pd

DATE_DTYPE_ALIASES = {
    "date",
    "datetime.date",
}

DATETIME_TZ_DTYPE_ALIASES = {
    "datetime",
    "datetime.datetime",
    "datetime64[ns, utc]",
    "timestamp with time zone",
}


class TemporalValueError(ValueError):
    def __init__(
        self,
        detail: str,
        *,
        field: str,
        expected_type: str,
        column_name: Optional[str] = None,
        parameter_name: Optional[str] = None,
        value: Any = None,
    ):
        self.detail = detail
        self.field = field
        self.expected_type = expected_type
        self.column_name = column_name
        self.parameter_name = parameter_name
        self.value_preview = _value_preview(value)
        super().__init__(detail)


def _value_preview(value: Any) -> str:
    preview = repr(value)
    if len(preview) > 160:
        return f"{preview[:157]}..."
    return preview


def _normalized_dtype(dtype: Any) -> str:
    return str(dtype or "").strip().lower()


def is_date_dtype(dtype: Any) -> bool:
    return _normalized_dtype(dtype) in DATE_DTYPE_ALIASES


def is_datetime_tz_dtype(dtype: Any) -> bool:
    return _normalized_dtype(dtype) in DATETIME_TZ_DTYPE_ALIASES


def temporal_kind_for_dtype(dtype: Any) -> Optional[str]:
    if is_date_dtype(dtype):
        return "date"
    if is_datetime_tz_dtype(dtype):
        return "datetime"
    return None


def _is_missing_value(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _parse_iso_datetime(value: str) -> datetime.datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    return datetime.datetime.fromisoformat(normalized)


def normalize_date_value(
    value: Any,
    *,
    field: str,
    column_name: Optional[str] = None,
    parameter_name: Optional[str] = None,
) -> Optional[datetime.date]:
    if _is_missing_value(value):
        return None

    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date()

    if isinstance(value, datetime.datetime):
        return value.date()

    if isinstance(value, datetime.date):
        return value

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            if "T" in stripped or " " in stripped:
                return _parse_iso_datetime(stripped).date()
            return datetime.date.fromisoformat(stripped)
        except ValueError as exc:
            raise TemporalValueError(
                "Invalid date value. Expected YYYY-MM-DD.",
                field=field,
                expected_type="date",
                column_name=column_name,
                parameter_name=parameter_name,
                value=value,
            ) from exc

    raise TemporalValueError(
        "Invalid date value. Expected YYYY-MM-DD.",
        field=field,
        expected_type="date",
        column_name=column_name,
        parameter_name=parameter_name,
        value=value,
    )


def normalize_datetime_value(
    value: Any,
    *,
    field: str,
    column_name: Optional[str] = None,
    parameter_name: Optional[str] = None,
) -> Optional[datetime.datetime]:
    if _is_missing_value(value):
        return None

    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        value = value.to_pydatetime()

    if isinstance(value, datetime.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise TemporalValueError(
                "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
                field=field,
                expected_type="datetime",
                column_name=column_name,
                parameter_name=parameter_name,
                value=value,
            )
        return value.astimezone(datetime.timezone.utc)

    if isinstance(value, datetime.date):
        raise TemporalValueError(
            "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
            field=field,
            expected_type="datetime",
            column_name=column_name,
            parameter_name=parameter_name,
            value=value,
        )

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if "T" not in stripped and " " not in stripped:
            raise TemporalValueError(
                "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
                field=field,
                expected_type="datetime",
                column_name=column_name,
                parameter_name=parameter_name,
                value=value,
            )
        try:
            parsed = _parse_iso_datetime(stripped)
        except ValueError as exc:
            raise TemporalValueError(
                "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
                field=field,
                expected_type="datetime",
                column_name=column_name,
                parameter_name=parameter_name,
                value=value,
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise TemporalValueError(
                "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
                field=field,
                expected_type="datetime",
                column_name=column_name,
                parameter_name=parameter_name,
                value=value,
            )
        return parsed.astimezone(datetime.timezone.utc)

    raise TemporalValueError(
        "Invalid datetime value. Expected an ISO 8601 datetime with an explicit timezone.",
        field=field,
        expected_type="datetime",
        column_name=column_name,
        parameter_name=parameter_name,
        value=value,
    )


def temporal_value_for_kind(
    value: Any,
    *,
    kind: str,
    field: str,
    column_name: Optional[str] = None,
    parameter_name: Optional[str] = None,
) -> Any:
    if kind == "date":
        return normalize_date_value(
            value,
            field=field,
            column_name=column_name,
            parameter_name=parameter_name,
        )
    if kind == "datetime":
        return normalize_datetime_value(
            value,
            field=field,
            column_name=column_name,
            parameter_name=parameter_name,
        )
    raise TemporalValueError(
        f"Unsupported temporal type {kind!r}.",
        field=field,
        expected_type=kind,
        column_name=column_name,
        parameter_name=parameter_name,
        value=value,
    )


def normalize_temporal_record_values(
    record: Mapping[str, Any],
    column_types_by_name: Mapping[str, Any],
    *,
    row_index: Optional[int] = None,
) -> dict[str, Any]:
    normalized = dict(record)
    for column_name, dtype in (column_types_by_name or {}).items():
        kind = temporal_kind_for_dtype(dtype)
        if kind is None or column_name not in normalized:
            continue
        field = (
            f"records[{row_index}].{column_name}"
            if row_index is not None
            else f"records[].{column_name}"
        )
        normalized[column_name] = temporal_value_for_kind(
            normalized[column_name],
            kind=kind,
            field=field,
            column_name=column_name,
        )
    return normalized


def normalize_temporal_dataframe_columns(
    data_frame: pd.DataFrame,
    column_types_by_name: Mapping[str, Any],
) -> pd.DataFrame:
    if data_frame.empty or not column_types_by_name:
        return data_frame

    normalized = data_frame.copy()
    for column_name, dtype in column_types_by_name.items():
        kind = temporal_kind_for_dtype(dtype)
        if kind is None or column_name not in normalized.columns:
            continue

        def normalize_cell(value: Any):
            return temporal_value_for_kind(
                value,
                kind=kind,
                field=column_name,
                column_name=column_name,
            )

        normalized[column_name] = normalized[column_name].map(normalize_cell)
    return normalized


def serialize_temporal_dataframe_columns_for_copy(
    data_frame: pd.DataFrame,
    column_types_by_name: Mapping[str, Any],
) -> pd.DataFrame:
    if data_frame.empty or not column_types_by_name:
        return data_frame

    serialized = data_frame.copy()
    for column_name, dtype in column_types_by_name.items():
        kind = temporal_kind_for_dtype(dtype)
        if kind is None or column_name not in serialized.columns:
            continue

        def serialize_cell(value: Any):
            if _is_missing_value(value):
                return None
            if kind == "date":
                return normalize_date_value(
                    value,
                    field=column_name,
                    column_name=column_name,
                ).isoformat()
            normalized_dt = normalize_datetime_value(
                value,
                field=column_name,
                column_name=column_name,
            )
            return normalized_dt.isoformat().replace("+00:00", "Z")

        serialized[column_name] = serialized[column_name].map(serialize_cell)
    return serialized

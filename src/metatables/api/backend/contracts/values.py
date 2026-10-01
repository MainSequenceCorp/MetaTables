"""Portable typed values at the API boundary, before database execution."""

import re
from datetime import datetime, timezone
from uuid import UUID

from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError


def utc_timestamp(value):
    try:
        if isinstance(value, str):
            fraction = re.search(r"\.(\d+)", value)
            if fraction and any(c != "0" for c in fraction[1][6:]):
                raise ValueError("sub-microsecond timestamp")
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or getattr(value, "nanosecond", 0)
        ):
            raise ValueError("timezone or precision")
        return value.astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise DataSourceAdmissionError(
            "invalid_timestamp",
            "Timestamps require an explicit timezone and microsecond precision.",
            status_code=422,
        ) from exc


def contract_value(value, kind):
    if value is None:
        return None
    kind = str(kind).lower()
    try:
        if kind == "uuid":
            return UUID(str(value))
        if kind in {"datetime", "timestamptz", "timestamp with time zone", "datetime64[ns, utc]"}:
            return utc_timestamp(value)
        if kind in {"bool", "boolean"} and not isinstance(value, bool):
            raise ValueError("boolean")
        return value
    except (TypeError, ValueError) as exc:
        raise DataSourceAdmissionError(
            "invalid_column_value", "Value does not match the column contract.", status_code=422
        ) from exc


def coerce_record(record, column_types):
    return {name: contract_value(value, column_types.get(name)) for name, value in record.items()}


def coerce_selection(params, column_types):
    """Normalize coordinate values; range bounds are handled by the shared query builder."""
    filters = params.get("dimension_filters")
    if filters:
        params["dimension_filters"] = {
            name: [contract_value(v, column_types.get(name)) for v in values]
            for name, values in filters.items()
        }
    if params.get("index_coordinates"):
        params["index_coordinates"] = [
            coerce_record(row, column_types) for row in params["index_coordinates"]
        ]
    if params.get("dimension_range_map"):
        rows = []
        for row in params["dimension_range_map"]:
            row = dict(row)
            if isinstance(row.get("coordinate"), dict):
                row["coordinate"] = coerce_record(row["coordinate"], column_types)
            else:
                for name in row.keys() & column_types.keys():
                    row[name] = contract_value(row[name], column_types[name])
            rows.append(row)
        params["dimension_range_map"] = rows
    return params

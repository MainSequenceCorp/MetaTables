"""Merge updater progress into a time-index table's catalog statistics."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from metatables.contracts.statistics_keys import statistics_key


class IndexStatisticsError(ValueError):
    pass


def coordinate_key(value: Any, data_type: str | None) -> str:
    """The statistics key of a dimension value read from a row, spelled as the client does.

    An engine may store a value in another type: SQLite and MySQL keep a UUID as 32 hex
    digits, and MySQL a boolean as an integer. A value of a column the catalog declares
    ``uuid`` or ``boolean`` is read back as one first; any other keeps its stored form.
    """
    kind = (data_type or "").lower()
    if kind == "uuid" and isinstance(value, str):
        try:
            value = UUID(value)
        except ValueError:
            pass
    elif kind in {"bool", "boolean"} and type(value) is int and value in (0, 1):
        value = bool(value)
    return statistics_key(value)


def _datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        result = datetime.fromtimestamp(value, tz=timezone.utc)
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise IndexStatisticsError("Invalid index timestamp") from exc
    else:
        raise IndexStatisticsError("Invalid index timestamp")
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _select(current: Any, incoming: Any, *, latest: bool) -> str | None:
    left, right = _datetime(current), _datetime(incoming)
    if left is not None and right is not None:
        selected = max(left, right) if latest else min(left, right)
    else:
        selected = left or right
    return selected.isoformat() if selected is not None else None


def _progress_tree(current: Any, incoming: Any, *, latest: bool) -> Any:
    if incoming is None:
        return deepcopy(current) if current is not None else {}
    if isinstance(incoming, dict) and not {"min", "max"} <= incoming.keys():
        current_map = current if isinstance(current, dict) else {}
        merged = deepcopy(current_map)
        for key, value in incoming.items():
            merged[str(key)] = _progress_tree(current_map.get(str(key)), value, latest=latest)
        return merged
    if isinstance(incoming, dict):
        incoming = incoming.get("max" if latest else "min")
    return _select(current, incoming, latest=latest)


def _value_leaf(current: Any, incoming: Any, *, latest: bool) -> Any:
    if current is None:
        return incoming
    if incoming is None:
        return current
    try:
        return max(current, incoming) if latest else min(current, incoming)
    except TypeError as exc:
        raise IndexStatisticsError("Incomparable column statistics") from exc


def _column_tree(current: Any, incoming: Any) -> Any:
    if not isinstance(incoming, dict):
        return current
    current_map = current if isinstance(current, dict) else {}
    if "min" in incoming or "max" in incoming:
        return {
            "min": _value_leaf(current_map.get("min"), incoming.get("min"), latest=False),
            "max": _value_leaf(current_map.get("max"), incoming.get("max"), latest=True),
        }
    merged = deepcopy(current_map)
    for key, value in incoming.items():
        merged[str(key)] = _column_tree(current_map.get(str(key)), value)
    return merged


def merge_index_statistics(stored: dict | None, incoming: dict) -> dict:
    """Return a new JSON value with monotone progress and recursive column bounds."""
    allowed = {
        "_GLOBAL_", "global_index_progress", "index_progress", "index_min",
        "multi_index_stats", "multi_index_column_stats",
    }
    if not isinstance(incoming, dict) or set(incoming) - allowed:
        raise IndexStatisticsError("Unexpected update-stat keys")
    nested = incoming.get("multi_index_stats") or {}
    if not isinstance(nested, dict) or set(nested) - {"_GLOBAL_", "index_progress", "index_min"}:
        raise IndexStatisticsError("Invalid multi_index_stats")
    global_progress = incoming.get("global_index_progress", incoming.get("_GLOBAL_", nested.get("_GLOBAL_")))
    progress = incoming.get("index_progress", nested.get("index_progress"))
    minimums = incoming.get("index_min", nested.get("index_min"))
    if not isinstance(global_progress, dict) or not isinstance(progress, dict) or not isinstance(minimums, dict):
        raise IndexStatisticsError("Global, progress, and minimum index statistics are required")
    if set(global_progress) - {"min", "max"}:
        raise IndexStatisticsError("Invalid global index statistics")
    columns = incoming.get("multi_index_column_stats") or {}
    if not isinstance(columns, dict):
        raise IndexStatisticsError("Invalid multi_index_column_stats")

    base = deepcopy(stored) if isinstance(stored, dict) else {}
    old_global = base.get("_GLOBAL_") or {}
    if not isinstance(old_global, dict):
        raise IndexStatisticsError("Invalid stored global statistics")
    base["_GLOBAL_"] = {
        "min": _select(old_global.get("min"), global_progress.get("min"), latest=False),
        "max": _select(old_global.get("max"), global_progress.get("max"), latest=True),
    }
    base["index_progress"] = _progress_tree(base.get("index_progress"), progress, latest=True)
    base["index_min"] = _progress_tree(base.get("index_min"), minimums, latest=False)
    existing_columns = base.get("multi_index_column_stats") or {}
    if not isinstance(existing_columns, dict):
        raise IndexStatisticsError("Invalid stored column statistics")
    merged_columns = deepcopy(existing_columns)
    for name, value in columns.items():
        merged_columns[str(name)] = _column_tree(existing_columns.get(str(name)), value)
    base["multi_index_column_stats"] = merged_columns
    return base

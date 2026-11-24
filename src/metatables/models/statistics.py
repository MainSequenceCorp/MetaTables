"""Update statistics of time-index tables and the payloads that carry them."""

from __future__ import annotations

import base64
import copy
import datetime
import gzip
import json
from collections.abc import Mapping, Sequence
from typing import Any

import pandas as pd
from mainsequence.client.utils import DateInfo, serialize_to_json
from mainsequence.logconf import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from metatables.contracts.statistics_keys import statistics_key


class BaseUpdateStatistics(BaseModel):
    """
    Backend-agnostic update-state envelope shared by updater types.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)


class UpdateStatistics(BaseUpdateStatistics):
    """
    Time-index-table progress statistics used by ``TimeIndexTableUpdater``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    global_index_progress: dict[str, datetime.datetime | None] | None = None
    index_progress: dict[str, Any] | None = None
    index_min: dict[str, Any] | None = None

    max_time_index_value: datetime.datetime | None = (
        None  # does not include filter applicable for 1d index
    )
    limit_update_time: datetime.datetime | None = None  # Optional updater time limit.

    _max_time_in_update_statistics: datetime.datetime | None = None  # include filter
    _initial_fallback_date: datetime.datetime | None = None

    multi_index_column_stats: dict[str, Any] | None = None
    is_backfill: bool = False

    @staticmethod
    def _to_utc_datetime(value: Any):
        # pandas / numpy friendly path first
        if hasattr(value, "to_pydatetime"):  # pandas.Timestamp
            value = value.to_pydatetime()
        # Handle numpy.datetime64 without importing numpy explicitly
        if type(value).__name__ == "datetime64":
            try:
                import pandas as pd  # only if available

                value = pd.to_datetime(value).to_pydatetime()
            except Exception:
                return value

        if isinstance(value, datetime.datetime):
            return (
                value.astimezone(datetime.UTC)
                if value.tzinfo
                else value.replace(tzinfo=datetime.UTC)
            )

        if isinstance(value, (int | float)):
            v = float(value)
            # seconds / ms / µs / ns heuristics by magnitude
            if v > 1e17:  # ns
                v /= 1e9
            elif v > 1e14:  # µs
                v /= 1e6
            elif v > 1e11:  # ms
                v /= 1e3
            return datetime.datetime.fromtimestamp(v, tz=datetime.UTC)

        if isinstance(value, str):
            s = value.strip()
            if s.endswith("Z"):  # ISO Z suffix
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.datetime.fromisoformat(s)
                return dt.astimezone(datetime.UTC) if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)
            except ValueError:
                return value

        return value

    @classmethod
    def _normalize_nested(cls, obj: Any):
        if obj is None:
            return None
        if isinstance(obj, dict):
            return {k: cls._normalize_nested(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [cls._normalize_nested(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(cls._normalize_nested(v) for v in obj)
        return cls._to_utc_datetime(obj)

    @field_validator(
        "global_index_progress",
        "multi_index_column_stats",
        mode="before",
    )
    @classmethod
    def _coerce_nested_timestamp_fields(cls, v):
        # Normalize before standard parsing so ints/strings become datetimes
        return cls._normalize_nested(v)

    @field_validator("index_progress", "index_min", mode="before")
    @classmethod
    def _coerce_identity_progress(cls, v):
        # Keep identity keys in the string form the API stores, so a UUID, int or
        # str lookup finds the same entry.
        return _normalize_update_stat_mapping_keys(cls._normalize_nested(v))

    @field_validator("max_time_index_value", mode="before")
    @classmethod
    def _coerce_max_time_index_value(cls, v):
        return cls._to_utc_datetime(v)

    def model_post_init(self, __context: Any) -> None:
        if self.global_index_progress is not None:
            global_max = self.global_index_progress.get("max")
            if global_max is not None:
                self.max_time_index_value = global_max

        if self._max_time_in_update_statistics is None:
            self._max_time_in_update_statistics = self.max_time_index_value

    def _progress_stats(self) -> dict[str, Any]:
        return self.index_progress or {}

    def _set_progress_stats(self, stats: dict[str, Any] | None) -> None:
        self.index_progress = _normalize_update_stat_mapping_keys(self._normalize_nested(stats))

    @classmethod
    def return_empty(cls):
        return cls()

    def pretty_print(self):
        print(f"{self.__class__.__name__} summary:")

        # DataFrame
        observation = getattr(self, "last_observation", None)
        if observation is None or observation.empty:
            print("  last_observation: empty DataFrame")
        else:
            rows, cols = observation.shape
            print(f"  last_observation: DataFrame with {rows} rows × {cols} columns")

        # Other attributes
        print(f"  max_time_index_value: {self.max_time_index_value}")
        print(f"  _max_time_in_update_statistics: {self._max_time_in_update_statistics}")

    def identity_values(self):
        return list(self._progress_stats().keys())

    def get_max_time_in_update_statistics(self):
        if not hasattr(self, "_max_time_in_update_statistics"):
            self._max_time_in_update_statistics = (
                self.max_time_index_value or self._initial_fallback_date
            )
        if self._max_time_in_update_statistics is None and self.index_progress is not None:
            values = self.get_index_progress_leaf_values()
            self._max_time_in_update_statistics = max(values) if values else None

        return self._max_time_in_update_statistics

    @property
    def is_any_identity_on_fallback_date(self) -> bool:
        """Return true if any index progress leaf equals _initial_fallback_date."""
        return any(
            value == self._initial_fallback_date for value in self.get_index_progress_leaf_values()
        )

    @property
    def are_all_identities_on_fallback_date(self) -> bool:
        """Return true if all index progress leaves equal _initial_fallback_date."""
        return all(
            value == self._initial_fallback_date for value in self.get_index_progress_leaf_values()
        )

    def get_columnar_identity_range_map_great_or_equal(
        self,
        extra_time_delta: datetime.timedelta | None = None,
        column_filter: list[str] | None = None,
    ):
        multi_index_column_stats = self.multi_index_column_stats or {}
        if column_filter is None:
            column_filter = list(multi_index_column_stats.keys())
        column_stats_by_column = {
            column_name: copy.deepcopy(multi_index_column_stats.get(column_name, {}))
            for column_name in column_filter
        }

        def _start_dt(bounds):
            dt = (
                (bounds or {}).get("max") if isinstance(bounds, dict) else bounds
            ) or self._initial_fallback_date
            if extra_time_delta:
                dt = dt + extra_time_delta
            return dt

        range_map = {
            col: {
                identity_value: DateInfo(
                    {
                        "start_date_operand": ">=",
                        "start_date": _start_dt(bounds),
                    }
                )
                for identity_value, bounds in col_stats.items()
            }
            for col, col_stats in column_stats_by_column.items()
            if col in column_filter
        }

        return range_map

    def get_identity_range_map_great_or_equal(
        self,
        extra_time_delta: datetime.timedelta | None = None,
    ):
        if extra_time_delta is None:
            range_map = {
                k: DateInfo(
                    {"start_date_operand": ">=", "start_date": v or self._initial_fallback_date}
                )
                for k, v in self._progress_stats().items()
            }
        else:
            range_map = {
                k: DateInfo(
                    {
                        "start_date_operand": ">=",
                        "start_date": (v or self._initial_fallback_date) + extra_time_delta,
                    }
                )
                for k, v in self._progress_stats().items()
            }
        return range_map

    def iter_index_progress_coordinates(
        self,
        *,
        identity_dimensions: Sequence[str],
    ) -> list[tuple[dict[str, Any], Any]]:
        """
        Return `(coordinate, timestamp)` leaves from canonical `index_progress`.

        `identity_dimensions` must match `index_names[1:]` for multidimensional
        stats. Callers must pass it explicitly; UpdateStatistics does not infer
        identity dimension names.
        """
        progress_stats = self._progress_stats()
        if not progress_stats:
            return []

        dimensions = list(identity_dimensions)
        coordinates: list[tuple[dict[str, Any], Any]] = []

        def _visit(node: Any, depth: int, coordinate: dict[str, Any]) -> None:
            if isinstance(node, dict):
                if depth >= len(dimensions):
                    raise ValueError(
                        "identity_dimensions must include a name for every "
                        "nested index_progress level."
                    )
                dimension_name = dimensions[depth]
                for key, value in node.items():
                    _visit(value, depth + 1, {**coordinate, dimension_name: key})
                return

            coordinates.append((coordinate, node))

        _visit(progress_stats, 0, {})
        return coordinates

    def get_index_progress_leaf_values(self) -> list[Any]:
        values: list[Any] = []

        def _visit(node: Any) -> None:
            if isinstance(node, dict):
                for value in node.values():
                    _visit(value)
                return
            if node is not None:
                values.append(node)

        _visit(self._progress_stats())
        return values

    def get_dimension_range_map_great_or_equal(
        self,
        *,
        identity_dimensions: Sequence[str],
        extra_time_delta: datetime.timedelta | None = None,
    ) -> list[dict[str, Any]]:
        dimension_range_map = []
        for coordinate, value in self.iter_index_progress_coordinates(
            identity_dimensions=identity_dimensions
        ):
            start_date = value or self._initial_fallback_date
            if start_date is not None and extra_time_delta is not None:
                start_date = start_date + extra_time_delta
            dimension_range_map.append(
                {
                    "coordinate": coordinate,
                    "start_date_operand": ">=",
                    "start_date": start_date,
                }
            )
        return dimension_range_map

    def get_last_update_for_identity(self, identity_value):
        return self._progress_stats().get(statistics_key(identity_value))

    def get_earliest_update_for_identity(self, identity_value):
        stats = self._progress_stats().get(statistics_key(identity_value))
        if not stats:
            return self._initial_fallback_date

        def _min_in_nested(node):
            # If this is a dict, recurse into its values
            if isinstance(node, dict):
                m = None
                for v in node.values():
                    cand = _min_in_nested(v)
                    if cand is not None and (m is None or cand < m):
                        m = cand
                return m
            # Leaf: assume it’s a timestamp (datetime or numeric)
            return node

        return _min_in_nested(stats)

    def filter_identity_level(
        self,
        level: int,
        filters: list,
    ):
        """
        Prune `self.index_progress` so that at the specified index level
        only the given keys remain.  Works for any depth of nesting.

        Parameters
        ----------
        level_name : str
            The name of the index-level to filter on (must be one of
            self.metadata.time_indexed_profile.index_names).
        filters : List
            The allowed values at that level.  Any branches whose key at
            `level_name` is not in this list will be removed.

        Returns
        -------
        self
            (Allows method chaining.)
        """
        # Determine the numeric depth of the target level
        #   0 == first identity level, 1 == second identity level, etc.
        target_depth = level - 1
        allowed = {statistics_key(value) for value in filters}

        # Special-case: filtering on the first identity level.
        if target_depth == 0:
            self._set_progress_stats(
                {
                    identity_value: stats
                    for identity_value, stats in self._progress_stats().items()
                    if identity_value in allowed
                }
            )
            return self

        default = self._initial_fallback_date

        def _prune(node: Any, current_depth: int) -> Any:
            # leaf timestamp
            if not isinstance(node, dict):
                return node

            # we've reached the level to filter
            if current_depth == target_depth:
                out: dict[str, Any] = {}
                for key in allowed:
                    if key in node:
                        out[key] = node[key]
                    else:
                        # missing filter → assign fallback date
                        out[key] = default
                return out

            # otherwise recurse deeper
            pruned: dict[str, Any] = {}
            for key, subnode in node.items():
                new_sub = _prune(subnode, current_depth + 1)
                # keep non-empty dicts or valid leaves
                if isinstance(new_sub, dict):
                    if new_sub:
                        pruned[key] = new_sub
                elif new_sub is not None:
                    pruned[key] = new_sub
            return pruned

        new_stats: dict[str, Any] = {}
        # stats dict sits at depth=1 under each top-level identity.
        for identity_value, stats in self._progress_stats().items():
            if stats is None:
                new_stats[identity_value] = {f: self._initial_fallback_date for f in allowed}
            else:
                pr = _prune(stats, current_depth=1)
                new_stats[identity_value] = pr or None

        self._set_progress_stats(new_stats)
        return self

    def _get_update_statistics_for_identity_values(
        self,
        identity_values: list | None,
        init_fallback_date=None,
    ):
        new_update_statistics = {}
        progress_stats = self.index_progress
        if identity_values is None:
            identity_values = list((progress_stats or {}).keys())

        for identity_value in identity_values:
            key = statistics_key(identity_value)
            if progress_stats and key in progress_stats:
                new_update_statistics[key] = progress_stats[key]
            else:
                new_update_statistics[key] = init_fallback_date

        def _max_in_nested(d):
            """
            Recursively find the max leaf value in a nested dict-of-dicts,
            where the leaves are comparable (e.g. datetime objects).
            Returns None if there are no leaves.
            """
            max_val = None
            for v in d.values():
                if isinstance(v, dict):
                    candidate = _max_in_nested(v)
                else:
                    candidate = v
                if candidate is not None and (max_val is None or candidate > max_val):
                    max_val = candidate
            return max_val

        _max_time_in_identity_statistics = (
            _max_in_nested(new_update_statistics)
            if len(new_update_statistics) > 0
            else init_fallback_date
        )

        return new_update_statistics, _max_time_in_identity_statistics

    def update_identity_scope(
        self,
        identity_values: list | None,
        *,
        init_fallback_date: datetime = None,
    ):
        new_update_statistics = self.index_progress

        if identity_values is not None:
            new_update_statistics, _max_time_in_identity_statistics = (
                self._get_update_statistics_for_identity_values(
                    identity_values=identity_values,
                    init_fallback_date=init_fallback_date,
                )
            )

        else:
            _max_time_in_identity_statistics = self.max_time_index_value or init_fallback_date

        new_multi_index_column_stats = self.multi_index_column_stats
        if (
            new_update_statistics is not None
            and self.max_time_index_value is not None
            and self.multi_index_column_stats is not None
        ):
            new_multi_index_column_stats = {
                k: v
                for k, v in self.multi_index_column_stats.items()
                if k in new_update_statistics.keys()
            }

        du = UpdateStatistics(
            index_progress=new_update_statistics,
            max_time_index_value=self.max_time_index_value,
            multi_index_column_stats=new_multi_index_column_stats,
        )
        du._max_time_in_update_statistics = _max_time_in_identity_statistics
        du._initial_fallback_date = init_fallback_date
        return du

    def __getitem__(self, key: Any) -> Any:
        if self.index_progress is None:
            raise KeyError(f"{key} not found (index_progress is None).")
        return self.index_progress[statistics_key(key)]

    def __setitem__(self, key: Any, value: Any) -> None:
        progress_stats = dict(self._progress_stats())
        progress_stats[statistics_key(key)] = self._normalize_nested(value)
        self._set_progress_stats(progress_stats)

    def __delitem__(self, key: Any) -> None:
        key = statistics_key(key)
        if not self.index_progress or key not in self.index_progress:
            raise KeyError(f"{key} not found in index_progress.")
        progress_stats = dict(self.index_progress)
        del progress_stats[key]
        self._set_progress_stats(progress_stats)

    def __iter__(self):
        """Iterate over keys."""
        if self.index_progress is None:
            return iter([])
        return iter(self.index_progress)

    def __len__(self) -> int:
        if not self.index_progress:
            return 0
        return len(self.index_progress)

    def keys(self):
        if not self.index_progress:
            return []
        return self.index_progress.keys()

    def values(self):
        if not self.index_progress:
            return []
        return self.index_progress.values()

    def items(self):
        if not self.index_progress:
            return []
        return self.index_progress.items()

    def filter_df_by_latest_value(self, df: pd.DataFrame) -> pd.DataFrame:
        names = list(df.index.names)
        time_level = names[0]
        identity_levels = [n for n in names if n != time_level]

        # Single-index time-index table fallback.
        if not identity_levels:
            if self.max_time_index_value is not None:
                df = df[df.index > self.max_time_index_value]
                return df
            else:
                return df

        # Build a mask by iterating over each row tuple + its timestamp
        mask = []
        progress_stats = self._progress_stats()
        for idx_tuple, ts in zip(df.index, df.index.get_level_values(time_level), strict=False):
            if not isinstance(idx_tuple, tuple):
                idx_tuple = (idx_tuple,)
            # map level names → values
            level_vals = dict(zip(names, idx_tuple, strict=False))

            nested = progress_stats
            for lvl in identity_levels:
                # Stored keys are strings; a UUID or int level value must be compared as one.
                key = statistics_key(level_vals[lvl])
                if not isinstance(nested, dict) or key not in nested:
                    # no prior stats for this subgroup → keep row
                    nested = None
                    break
                nested = nested[key]

            # if we couldn’t find a prior timestamp, or this ts is newer, keep it
            if nested is None or ts > nested:
                mask.append(True)
            else:
                # ts ≤ last seen → filter out
                mask.append(False)

        # apply the mask
        df = df[mask]

        # drop any exact duplicate multi‐index rows that remain
        dup = df.index.duplicated(keep="first")
        if dup.any():
            n = dup.sum()
            logger.warning(f"Removed {n} duplicated rows after filtering.")
            df = df[~dup]
        return df


def _assign_nested_coordinate(root: dict[Any, Any], keys: list[Any], value: Any) -> None:
    if not keys:
        return
    normalized_keys = [statistics_key(key) for key in keys]
    sub = root
    for key in normalized_keys[:-1]:
        existing = sub.setdefault(key, {})
        if not isinstance(existing, dict):
            raise ValueError("Update statistics coordinate keys collide after JSON normalization.")
        sub = existing
    final_key = normalized_keys[-1]
    if final_key in sub:
        raise ValueError("Update statistics coordinate keys collide after JSON normalization.")
    sub[final_key] = value


def _normalize_update_stat_mapping_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = statistics_key(key)
            if normalized_key in normalized:
                raise ValueError(
                    "Update statistics coordinate keys collide after JSON normalization: "
                    f"{normalized_key!r}."
                )
            normalized[normalized_key] = _normalize_update_stat_mapping_keys(item)
        return normalized
    if isinstance(value, list):
        return [_normalize_update_stat_mapping_keys(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_update_stat_mapping_keys(item) for item in value]
    return value


def get_index_progress_chunk_stats(chunk_df, time_index_name, index_names):
    index_names = list(index_names)
    chunk_stats = {
        "_GLOBAL_": {
            "max": UpdateStatistics._to_utc_datetime(chunk_df[time_index_name].max()),
            "min": UpdateStatistics._to_utc_datetime(chunk_df[time_index_name].min()),
        },
        "index_progress": {},
        "index_min": {},
    }
    grouped_dates = None
    if len(index_names) > 1:
        identity_dimensions = index_names[1:]
        grouped_dates = chunk_df.groupby(identity_dimensions)[time_index_name].agg(["min", "max"])
        df = grouped_dates.reset_index()

        for _, row in df.iterrows():
            keys = [row[level] for level in identity_dimensions]
            _assign_nested_coordinate(
                chunk_stats["index_progress"],
                keys,
                UpdateStatistics._to_utc_datetime(row["max"]),
            )
            _assign_nested_coordinate(
                chunk_stats["index_min"],
                keys,
                UpdateStatistics._to_utc_datetime(row["min"]),
            )
    return chunk_stats, grouped_dates


def combine_index_min_max_stats(index_min: dict[str, Any], index_progress: dict[str, Any]):
    if not isinstance(index_progress, dict):
        return {"min": index_min, "max": index_progress}

    combined = {}
    for key, progress_value in index_progress.items():
        min_value = index_min.get(key) if isinstance(index_min, dict) else None
        if isinstance(progress_value, dict):
            combined[key] = combine_index_min_max_stats(min_value or {}, progress_value)
        else:
            combined[key] = {"min": min_value, "max": progress_value}
    return combined


def request_to_datetime(value: Any):
    return UpdateStatistics._to_utc_datetime(value)


class LastUpdateMultiIndexStatsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, arbitrary_types_allowed=True)

    global_stats: dict[str, Any] = Field(..., alias="_GLOBAL_")
    index_progress: dict[str, Any] = Field(default_factory=dict)
    index_min: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_mapping_keys(cls, value: Any) -> Any:
        return _normalize_update_stat_mapping_keys(value)

    def to_payload(self) -> dict[str, Any]:
        return {
            "_GLOBAL_": self.global_stats,
            "index_progress": self.index_progress,
            "index_min": self.index_min,
        }


class LastUpdateIndexTimePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, arbitrary_types_allowed=True)

    global_stats: dict[str, Any] | None = Field(default=None, alias="_GLOBAL_")
    global_index_progress: dict[str, Any] | None = None
    index_progress: dict[str, Any] | None = None
    index_min: dict[str, Any] | None = None
    multi_index_stats: LastUpdateMultiIndexStatsPayload | None = None
    multi_index_column_stats: dict[str, Any] | None = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_mapping_keys(cls, value: Any) -> Any:
        return _normalize_update_stat_mapping_keys(value)

    @model_validator(mode="after")
    def _validate_shape(self):
        top_level_progress_keys = [
            self.global_stats is not None,
            self.global_index_progress is not None,
            self.index_progress is not None,
            self.index_min is not None,
        ]
        has_top_level_shape = any(top_level_progress_keys)
        if self.multi_index_stats is not None and has_top_level_shape:
            raise ValueError("Use either multi_index_stats or top-level progress fields, not both.")

        if self.multi_index_stats is None:
            if self.global_stats is not None and self.global_index_progress is not None:
                raise ValueError("Use either _GLOBAL_ or global_index_progress, not both.")
            if (self.global_stats is None and self.global_index_progress is None) or (
                self.index_progress is None or self.index_min is None
            ):
                raise ValueError(
                    "Top-level payloads require global_index_progress or _GLOBAL_, "
                    "index_progress, and index_min."
                )
        return self

    def to_nested_payload(self) -> dict[str, Any]:
        if self.multi_index_stats is not None:
            multi_index_stats = self.multi_index_stats.to_payload()
        else:
            multi_index_stats = {
                "_GLOBAL_": self.global_index_progress or self.global_stats,
                "index_progress": self.index_progress or {},
                "index_min": self.index_min or {},
            }

        return {
            "multi_index_stats": multi_index_stats,
            "multi_index_column_stats": self.multi_index_column_stats or {},
        }


def update_statistics_from_payload(payload: Mapping[str, Any]) -> UpdateStatistics:
    """``UpdateStatistics`` from a ``get-stats`` answer, as a chunk insert also gives it."""
    if "update_statistics" in payload and isinstance(payload["update_statistics"], Mapping):
        payload = payload["update_statistics"]
    multi_index_stats = payload.get("multi_index_stats") or {}
    return UpdateStatistics(
        global_index_progress=(
            payload.get("global_index_progress")
            or multi_index_stats.get("_GLOBAL_")
            or multi_index_stats.get("global_index_progress")
        ),
        index_progress=payload.get("index_progress") or multi_index_stats.get("index_progress"),
        index_min=payload.get("index_min") or multi_index_stats.get("index_min"),
        multi_index_column_stats=payload.get("multi_index_column_stats"),
    )


def compressed_update_statistics(**statistics: Any) -> str:
    """Statistics as set-last-update-index-time-from-update-stats and a chunk insert take them."""
    data_to_comp = build_last_update_index_time_payload(**statistics)
    chunk_json_str = json.dumps(serialize_to_json(data_to_comp))
    return base64.b64encode(gzip.compress(chunk_json_str.encode("utf-8"))).decode("utf-8")


def build_last_update_index_time_payload(
    *,
    global_index_progress: dict[str, Any] | None = None,
    index_progress: dict[str, Any] | None = None,
    index_min: dict[str, Any] | None = None,
    multi_index_stats: dict[str, Any] | None = None,
    multi_index_column_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if multi_index_stats is not None and any(
        value is not None for value in [global_index_progress, index_progress, index_min]
    ):
        raise ValueError("Use either multi_index_stats or top-level progress fields, not both.")

    raw_payload: dict[str, Any] = {"multi_index_column_stats": multi_index_column_stats or {}}
    if multi_index_stats is not None:
        raw_payload["multi_index_stats"] = multi_index_stats
    else:
        raw_payload.update(
            {
                "global_index_progress": global_index_progress,
                "index_progress": index_progress,
                "index_min": index_min,
            }
        )

    normalized_payload = _normalize_update_stat_mapping_keys(raw_payload)
    return LastUpdateIndexTimePayload.model_validate(normalized_payload).to_nested_payload()

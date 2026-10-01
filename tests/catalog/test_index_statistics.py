"""Updater statistics preserve monotone global and coordinate progress."""

from __future__ import annotations

import pytest

from metatables.api.backend.domain.index_statistics import (
    IndexStatisticsError,
    merge_index_statistics,
)


def test_nested_progress_and_column_bounds_merge_without_regression():
    first = merge_index_statistics(
        {},
        {
            "multi_index_stats": {
                "_GLOBAL_": {"min": "2026-03-02T00:00:00Z", "max": "2026-03-04T00:00:00Z"},
                "index_progress": {"account-a": {"asset-1": "2026-03-04T00:00:00Z"}},
                "index_min": {"account-a": {"asset-1": "2026-03-02T00:00:00Z"}},
            },
            "multi_index_column_stats": {"price": {"account-a": {"asset-1": {"min": 2, "max": 5}}}},
        },
    )
    second = merge_index_statistics(
        first,
        {
            "multi_index_stats": {
                "_GLOBAL_": {"min": "2026-03-01T00:00:00Z", "max": "2026-03-03T00:00:00Z"},
                "index_progress": {"account-a": {"asset-1": "2026-03-03T00:00:00Z"}},
                "index_min": {"account-a": {"asset-1": "2026-03-01T00:00:00Z"}},
            },
            "multi_index_column_stats": {"price": {"account-a": {"asset-1": {"min": 1, "max": 4}}}},
        },
    )
    assert second["_GLOBAL_"]["min"].startswith("2026-03-01")
    assert second["_GLOBAL_"]["max"].startswith("2026-03-04")
    assert second["index_progress"]["account-a"]["asset-1"].startswith("2026-03-04")
    assert second["index_min"]["account-a"]["asset-1"].startswith("2026-03-01")
    assert second["multi_index_column_stats"]["price"]["account-a"]["asset-1"] == {
        "min": 1, "max": 5
    }
    assert first["_GLOBAL_"]["min"].startswith("2026-03-02")


def test_rejects_unknown_keys_and_incomparable_bounds():
    with pytest.raises(IndexStatisticsError, match="Unexpected"):
        merge_index_statistics({}, {"unexpected": True})
    with pytest.raises(IndexStatisticsError, match="Incomparable"):
        merge_index_statistics(
            {"multi_index_column_stats": {"price": {"min": 1, "max": 2}}},
            {
                "global_index_progress": {"min": None, "max": None},
                "index_progress": {},
                "index_min": {},
                "multi_index_column_stats": {"price": {"min": "unknown", "max": 3}},
            },
        )

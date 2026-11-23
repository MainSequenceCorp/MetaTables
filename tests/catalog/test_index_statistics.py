"""Updater statistics preserve monotone global and coordinate progress."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa

from metatables import UpdateStatistics
from metatables.api.backend.backends.relational import RelationalTables
from metatables.api.backend.domain.index_statistics import (
    IndexStatisticsError,
    coordinate_key,
    merge_index_statistics,
)

ACCOUNT = UUID("2c22742a-5df6-4467-a1e1-f5099be08541")
LAST = datetime(2026, 1, 3, tzinfo=timezone.utc)


@pytest.mark.parametrize(("stored", "data_type", "held"), [
    (True, "boolean", np.True_),
    (1, "boolean", True),  # MySQL keeps a boolean as an integer.
    (None, "text", None),
    (datetime(2026, 1, 1, 18, tzinfo=timezone(timedelta(hours=-6))), "timestamptz",
     pd.Timestamp("2026-01-02", tz="UTC")),
    (ACCOUNT.hex, "uuid", ACCOUNT),  # SQLite and MySQL keep a UUID as 32 hex digits.
    (ACCOUNT, "uuid", ACCOUNT),
    (np.int64(7), "integer", 7),
    ("SPY", "text", "SPY"),
    ("not-a-uuid", "uuid", "not-a-uuid"),
])
def test_the_api_keys_a_stored_value_as_the_client_looks_up_the_value(stored, data_type, held):
    # MetaTables #140: the API wrote str(value), so 'True', 'None' and a spaced timestamp.
    stats = UpdateStatistics(index_progress={coordinate_key(stored, data_type): LAST})
    assert stats.get_last_update_for_identity(held) == LAST


def test_relational_statistics_read_stored_uuids_and_integer_booleans_as_values():
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    reading = sa.Table("reading", metadata, sa.Column("time_index", sa.DateTime),
                       sa.Column("account", sa.CHAR(32)), sa.Column("active", sa.Integer))
    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(sa.insert(reading), [
            {"time_index": datetime(2026, 1, day), "account": ACCOUNT.hex, "active": 1}
            for day in (1, 2, 3)
        ])
        stats = RelationalTables(SimpleNamespace(source=None)).extrema(
            connection, reading, "time_index", ("account", "active"),
            column_types={"account": "uuid", "active": "boolean"},
        )
    assert stats["index_progress"] == {str(ACCOUNT): {"true": LAST.isoformat()}}
    assert stats["index_min"] == {str(ACCOUNT): {"true": "2026-01-01T00:00:00+00:00"}}


def test_the_relational_rebuild_reads_as_the_caller_with_the_catalog_types(tmp_path):
    # MetaTables #141: a stand-in for MySQL, which keeps a UUID as 32 hex digits and a
    # boolean as an integer; SQLite stores them the same way.
    from uuid import uuid4

    from metatables.api.backend.backends.access import ExecutionIdentity
    from metatables.api.backend.backends.hosted import MySQLCatalog

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'physical.sqlite'}")
    metadata = sa.MetaData()
    reading = sa.Table("reading", metadata, sa.Column("time_index", sa.DateTime),
                       sa.Column("account", sa.CHAR(32)), sa.Column("active", sa.Integer))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(reading), [
            {"time_index": datetime(2026, 1, day), "account": ACCOUNT.hex, "active": 1}
            for day in (1, 2, 3)
        ])
    identity = ExecutionIdentity(uuid4(), "caller_role", None, frozenset(), frozenset())
    catalog = SimpleNamespace(column_type=MySQLCatalog().column_type,
                              physical_schema=lambda source, schema: None,
                              configure_operation=lambda connection, write: None)
    tables = RelationalTables(SimpleNamespace(
        source=SimpleNamespace(storage_access_mode="read_write", execution_identity=identity),
        connection=engine.connect, catalog=catalog,
    ))

    def rebuild():
        return tables.rebuild_statistics(
            physical_schema=None, physical_table_name="reading", time_index_name="time_index",
            identity_dimensions=("account", "active"),
            column_types={"time_index": "timestamp with time zone", "account": "uuid",
                          "active": "boolean"},
        )

    assert rebuild() == {
        "_GLOBAL_": {"min": "2026-01-01T00:00:00+00:00", "max": LAST.isoformat()},
        "index_progress": {str(ACCOUNT): {"true": LAST.isoformat()}},
        "index_min": {str(ACCOUNT): {"true": "2026-01-01T00:00:00+00:00"}},
    }
    with engine.begin() as connection:
        connection.execute(sa.delete(reading))
    # An empty table has a null _GLOBAL_, as the native rebuild returns.
    assert rebuild() == {"_GLOBAL_": {"min": None, "max": None}, "index_progress": {},
                         "index_min": {}}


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

"""Updater configurations with dates and times hash and rebuild (#94)."""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import BaseModel

import metatables.updaters.configuration as update_configuration


class ExecutionWindow(BaseModel):
    start: dt.time = dt.time(9, 0)
    end: dt.time = dt.time(16, 0)


def config(kwargs):
    return update_configuration.create_config(updater_class_name="Probe", kwargs=kwargs)


@pytest.mark.parametrize("kwargs", [
    {"start": dt.time(9, 0)},
    {"start": dt.time(9, 0, 30, tzinfo=dt.UTC)},
    {"start": dt.date(2026, 1, 2)},
    {"window": ExecutionWindow()},
    {"windows": [dt.time(9, 0), dt.date(2026, 1, 2)]},
])
def test_dates_and_times_hash(kwargs):
    first = config(kwargs)
    assert first.update_hash.startswith("probe_")
    assert config(kwargs).update_hash == first.update_hash


def test_distinct_dates_and_times_hash_differently():
    assert config({"start": dt.time(9, 0)}).update_hash != config({"start": dt.time(10, 0)}).update_hash
    assert config({"start": dt.date(2026, 1, 2)}).update_hash != config({"start": dt.date(2026, 1, 3)}).update_hash


def test_existing_datetime_and_timedelta_hashes_do_not_change():
    # Values reported in #94 before the fix; a datetime must keep its own serializer.
    assert config({"start": dt.datetime(2026, 1, 2, 9, 0, tzinfo=dt.UTC)}).update_hash == (
        "probe_481ed100554b7a16db07a4f9f5b7b541")
    assert config({"lag": dt.timedelta(minutes=5)}).update_hash == "probe_96f88b188e901194c7fb0691a525583c"


def test_a_pydantic_time_field_rebuilds_as_a_time():
    serialized = update_configuration.serialize_argument(ExecutionWindow(start=dt.time(8, 30)))
    rebuilt = update_configuration.ConfigRebuilder().rebuild(serialized)
    assert rebuilt == ExecutionWindow(start=dt.time(8, 30))
    assert isinstance(rebuilt.start, dt.time)

"""Representative behavior checks for client value methods."""
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pandas as pd
import pytest

from metatables.models.data_source import DataSource
from metatables.models.statistics import (
    LastUpdateIndexTimePayload,
    LastUpdateMultiIndexStatsPayload,
    UpdateStatistics,
)


@pytest.mark.parametrize(('mode','reads','writes'), [('read_write', True, True), ('read_only', True, False), ('disabled', False, False)])
def test_data_source_runtime_access_properties(mode, reads, writes):
    source = DataSource(uid='source', class_type='postgresql', storage_access_mode=mode)
    assert source.allows_runtime_reads is reads
    assert source.allows_runtime_writes is writes

def test_update_statistics_public_mapping_coordinate_and_filter_behaviors(capsys):
    date = datetime(2026,9,28,tzinfo=timezone.utc)
    stats = UpdateStatistics(index_progress={'a': {'x': date}, 'b': {'y': date}},
                             index_min={'a': {'x': date}, 'b': {'y': date}})
    assert stats.identity_values() == ['a','b']
    assert list(stats.keys()) == ['a','b']
    assert len(list(stats.values())) == 2 and len(list(stats.items())) == 2
    assert stats.get_last_update_for_identity('a') == {'x': date}
    assert stats.get_earliest_update_for_identity('a') == date
    assert stats.get_index_progress_leaf_values() == [date,date]
    assert stats.get_max_time_in_update_statistics() == date
    coordinates = stats.iter_index_progress_coordinates(identity_dimensions=['asset','venue'])
    assert coordinates == [({'asset':'a','venue':'x'},date),({'asset':'b','venue':'y'},date)]
    assert len(stats.get_dimension_range_map_great_or_equal(identity_dimensions=['asset','venue'])) == 2
    assert stats.filter_identity_level(1, ['a']).identity_values() == ['a']
    stats.pretty_print()
    assert 'UpdateStatistics summary:' in capsys.readouterr().out
    assert UpdateStatistics.return_empty().identity_values() == []

def test_last_update_payloads_preserve_nested_timestamp_shapes():
    date = '2026-09-28T00:00:00Z'
    multi = LastUpdateMultiIndexStatsPayload.model_validate({'_GLOBAL_': {'max': date}, 'index_progress': {'a': date}})
    assert multi.to_payload()['_GLOBAL_']['max'] == date
    nested = LastUpdateIndexTimePayload.model_validate({'global_index_progress': {'max': date}, 'index_progress': {'a': date}, 'index_min': {'a': date}})
    result = nested.to_nested_payload()
    assert result['multi_index_stats']['_GLOBAL_']['max'] == date


@pytest.mark.parametrize('key', [UUID('2c22742a-5df6-4467-a1e1-f5099be08541'), 7, 'SPY'])
def test_update_statistics_find_a_key_by_its_value_not_only_its_string(key):
    # The API keys progress with str(value); rows and callers carry the value itself.
    last = datetime(2026, 1, 3, tzinfo=timezone.utc)
    stats = UpdateStatistics(global_index_progress={'max': last}, index_progress={str(key): last})
    times = pd.date_range('2026-01-01', periods=4, tz='UTC').as_unit('ns')
    frame = pd.DataFrame({'time_index': times, 'key': [key] * 4, 'v': [1.0, 2.0, 3.0, 4.0]})
    kept = stats.filter_df_by_latest_value(frame.set_index(['time_index', 'key']))
    assert kept.index.get_level_values('time_index').tolist() == [times[3]]
    assert stats.get_last_update_for_identity(key) == last
    assert stats.get_earliest_update_for_identity(key) == last
    assert stats[key] == last
    assert stats.update_identity_scope([key]).get_last_update_for_identity(key) == last
    assert stats.filter_identity_level(1, [key]).identity_values() == [str(key)]


def test_update_statistics_store_value_keys_as_strings_at_every_level():
    account, venue = uuid4(), 7
    last = datetime(2026, 1, 3, tzinfo=timezone.utc)
    stats = UpdateStatistics(index_progress={account: {venue: last}})
    assert stats.index_progress == {str(account): {'7': last}}
    times = pd.date_range('2026-01-01', periods=4, tz='UTC').as_unit('ns')
    frame = pd.DataFrame({'time_index': times, 'account': [account] * 4, 'venue': [venue] * 4, 'v': 1.0})
    kept = stats.filter_df_by_latest_value(frame.set_index(['time_index', 'account', 'venue']))
    assert kept.index.get_level_values('time_index').tolist() == [times[3]]
    other = uuid4()
    stats[other] = {venue: last}
    assert stats.index_progress[str(other)] == {'7': last}
    del stats[other]
    assert stats.identity_values() == [str(account)]

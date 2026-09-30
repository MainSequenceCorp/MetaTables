"""Representative behavior checks for client value methods."""
from datetime import datetime, timezone

import pandas as pd
import pytest

from metatables.models import (
    DataSource,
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

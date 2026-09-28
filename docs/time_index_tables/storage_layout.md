# Time-index table storage layout

The first ported domain contract is the version 1 storage layout in
[`api.backend.contracts.storage_layouts`](../../api/backend/contracts/storage_layouts.py).
It came from Django TS Manager's
[`storage_layouts.py`](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/storage_layouts.py)
without Django imports. It validates metadata and renders an index plan; it
does not create a physical table or index.

## Coordinate and validation rules

A time-index table has one time column and zero or more ordered identity
dimensions. `index_names[0]` is the time column and `index_names[1:]` are the
identity dimensions. The layout requires these relationships:

| Field | Required value |
| --- | --- |
| `time_index.name` | The table's `time_index_name`. |
| `identity_dimensions` | `index_names[1:]`, in order. |
| `index_progress.grain` | The identity dimensions. |
| `uniqueness.columns` | Time column followed by all identity dimensions. |
| `tail_delete.scope_dimensions` | The identity dimensions. |

Every named time, identity, or secondary-index column must exist in the table
contract's columns. Secondary-index names must be unique and valid PostgreSQL
identifiers; secondary indexes need at least one column. Unknown layout fields
are rejected. Validation errors are grouped by field in
`StorageLayoutValidationError.errors`.

For example, a table indexed by `observation_time` and `asset_uid` has a
time-first unique coordinate and an asset lookup index:

```python
from api.backend.contracts.storage_layouts import (
    normalize_storage_layout,
    render_physical_index_plan,
)

columns = {"observation_time": "timestamptz", "asset_uid": "uuid"}
layout = normalize_storage_layout(
    None,
    time_index_name="observation_time",
    index_names=["observation_time", "asset_uid"],
    columns_by_name=columns,
)
assert layout["uniqueness"]["columns"] == ["observation_time", "asset_uid"]
plan = render_physical_index_plan(
    layout,
    time_index_name="observation_time",
    index_names=["observation_time", "asset_uid"],
    columns_by_name=columns,
)
assert plan["time_idx"]["query"] == 'USING BRIN ("observation_time")'
```

The default partitioning strategy is `backend_default`. PostgreSQL index
hints default to BRIN for time and BTREE for secondary lookup and uniqueness;
Timescale partitioning defaults to the backend choice. Rendering only produces
SQL fragments; the later physical backend adapter is responsible for executing
them safely, handling database failures, and coordinating with catalog state.

The focused checks are in
[`tests/contracts/test_storage_layouts.py`](../../tests/contracts/test_storage_layouts.py).

"""Read boundaries independent of a running database service."""

from uuid import uuid4

import pytest

from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.backends.relation_tables import (
    RelationContext,
    RelationError,
    filter_value,
)
from metatables.api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)


def test_missing_sqlite_source_is_never_created(tmp_path):
    path = tmp_path / "absent database.sqlite"
    source = RuntimeDataSource(
        uid=uuid4(),
        class_type="sqlite",
        status="AVAILABLE",
        storage_access_mode="read_only",
        connection=SQLiteConnectionSettings(path),
    )
    with pytest.raises(RelationError, match="relation_access_failed"):
        backend_for(source).tables.discover_relations(
            context=RelationContext.start(), external=True
        )
    assert not path.exists()


@pytest.mark.parametrize(
    "kind,value",
    [
        ("int64", "1; DELETE"),
        ("bool", 1),
        ("decimal", "NaN"),
        ("string", {"sql": "SELECT 1"}),
        ("json", {"x": 1}),
        ("uuid", "invalid"),
        ("date", "2026-90-10"),
    ],
)
def test_relation_filter_rejects_values_outside_column_type(kind, value):
    with pytest.raises(RelationError, match="invalid_relation_filter"):
        filter_value(value, kind)

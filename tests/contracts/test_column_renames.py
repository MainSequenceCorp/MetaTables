"""Which columns a run's revisions rename, and what follows them (ADR 0039)."""

import pytest

from metatables.api.backend.operations.finalize_managed import renamed_keys
from metatables.migrations.history import TableEvent
from metatables.migrations.renames import follow


def rename(old, new, table="prices", revision="0002"):
    return TableEvent(revision, "rename_column", None, table, new, column=old)


@pytest.mark.parametrize("events, columns", [
    ([rename("key", "symbol")], {"key": "symbol"}),
    ([rename("key", "tmp"), rename("tmp", "symbol")], {"key": "symbol"}),
    ([rename("a", "tmp"), rename("b", "a"), rename("tmp", "b")], {"a": "b", "b": "a"}),
    ([rename("key", "symbol"), rename("symbol", "key")], {}),
    # The old name taken by a new column, then renamed: that column was never the table's.
    ([rename("key", "symbol"), rename("key", "other")], {"key": "symbol"}),
    ([rename("key", "symbol"), TableEvent("0002", "drop_column", None, "prices", column="symbol")], {}),
    # Through a table rename, and not another table's.
    ([TableEvent("0002", "rename", None, "prices", "quotes"), rename("key", "symbol", "quotes"),
      rename("close", "last", "other")], {"key": "symbol"}),
], ids=["one", "chain", "swap", "back", "reused-name", "dropped", "renamed-table"])
def test_follow_gives_each_renamed_column_its_last_name(events, columns):
    assert dict(follow(events, None, "prices", frozenset({"0002"})).columns) == columns


def test_a_column_renamed_by_a_revision_already_applied_is_not_renamed_again():
    assert follow([rename("key", "symbol", revision="0001")], None, "prices", frozenset({"0002"})).columns == {}


def test_what_was_kept_under_an_old_name_moves_and_a_taken_over_name_starts_empty():
    kept = {"key": "about key", "close": "about close", "symbol": "about the old symbol"}
    assert renamed_keys(kept, {"key": "symbol"}) == {"symbol": "about key", "close": "about close"}
    assert renamed_keys(kept, {"key": "close", "close": "key"}) == {
        "close": "about key", "key": "about close", "symbol": "about the old symbol"}

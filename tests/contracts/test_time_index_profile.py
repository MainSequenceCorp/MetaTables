"""When a time-index table's stored profile is stale (ADR 0039, MetaTables #197)."""

import pytest

from metatables.contracts.time_index_profile import profile_is_stale

OLD, NEW = ["time_index", "key"], ["time_index", "order_uid"]


def contract(*indexes, primary=()):
    return {
        "columns": [{"name": name, "primary_key": name in primary}
                    for name in ("time_index", "key", "order_uid", "close")],
        "indexes": [{"columns": columns, "unique": unique, **extra} for columns, unique, extra in indexes],
    }


@pytest.mark.parametrize("table_contract, stale", [
    (contract((NEW, True, {})), True),
    (contract((NEW[::-1], True, {})), True),
    (contract(primary=NEW), True),
    # The table still has the stored key: the model asks for another one.
    (contract((OLD, True, {})), False),
    (contract((OLD, True, {}), (NEW, True, {})), False),
    # Nothing makes the declared columns a key.
    (contract((NEW, False, {})), False),
    (contract((NEW, True, {"expression": "lower(order_uid)"})), False),
    (contract((["time_index"], True, {})), False),
    (contract(), False),
    (None, False),
], ids=["index", "other-order", "primary-key", "stored-key", "both-keys", "not-unique",
        "expression", "time-only", "no-key", "no-contract"])
def test_a_profile_is_stale_when_the_table_has_only_the_declared_key(table_contract, stale):
    assert profile_is_stale(table_contract, OLD, NEW) is stale

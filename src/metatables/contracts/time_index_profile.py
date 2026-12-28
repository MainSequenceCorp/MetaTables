"""When a time-index table's stored profile is stale; shared by the client and the API."""

from collections.abc import Mapping, Sequence
from typing import Any


def unique_keys(table_contract: Mapping[str, Any] | None) -> set[frozenset[str]]:
    """The column sets a table contract says are unique: its primary key and unique indexes."""
    contract = table_contract or {}
    keys = {frozenset(str(column["name"]) for column in contract.get("columns") or ()
                      if column.get("primary_key"))}
    keys |= {frozenset(map(str, index.get("columns") or ())) for index in contract.get("indexes") or ()
             if index.get("unique") and not index.get("expression")}
    return keys - {frozenset()}


def profile_is_stale(table_contract: Mapping[str, Any] | None, stored: Sequence[str],
                     declared: Sequence[str]) -> bool:
    """Whether the table is keyed by ``declared`` and no longer by the profile's ``stored``.

    Upgrades before 0.1.94 gave a table another key and kept its profile (MetaTables #197).
    A table that still has the stored key is not stale: a model that declares another one
    asks for a new key, which ADR 0039 refuses.
    """
    keys = unique_keys(table_contract)
    return frozenset(declared) in keys and frozenset(stored) not in keys

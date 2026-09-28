"""A complete offline local-storage round trip in an explicit directory."""
from pathlib import Path
from uuid import uuid4

from metatables.local_data import get_duckdb_interface_class, get_sqlite_interface_class

from .updater import BalanceConfig, sample_balances


def round_trip(directory: Path, *, engine: str = "sqlite"):
    import datetime
    if engine == "sqlite":
        adapter_class = get_sqlite_interface_class()
    elif engine == "duckdb":
        adapter_class = get_duckdb_interface_class()
    else:
        raise ValueError("Choose sqlite or duckdb")
    adapter = adapter_class(db_path=directory)
    try:
        frame = sample_balances(BalanceConfig(
            account_uid=uuid4(), start=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )).reset_index()
        frame["account_uid"] = frame["account_uid"].astype(str)
        adapter.upsert(frame, "balances", index_names=["time_index", "account_uid"], time_index_name="time_index")
        return adapter.read("balances", index_names=["time_index", "account_uid"], time_index_name="time_index")
    finally:
        adapter.con.close()

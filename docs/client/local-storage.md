# Local storage

Local file adapters are part of MetaTables. They are separate from both the SDK
DataSource directory and the API's local runtime profile.

- DuckDB requires the `local-data` extra.
- SQLite uses the standard library driver.
- `METATABLES_LOCAL_DATA_PATH` sets the common directory, defaulting to
  `~/meta_tables/data`.
- Adapter-specific `DUCKDB_PATH` and `SQLITE_PATH` or constructor paths select the
  corresponding file locations.

[The local-storage example](../examples/local_storage.py) is an offline SQLite
round trip with an explicit directory:

```python
from pathlib import Path
from examples.local_storage import round_trip

frame = round_trip(Path("./scratch/ledger"))
```

Pass `engine="duckdb"` to the same function after installing the `local-data`
extra to exercise the DuckDB adapter. Both engines are covered by example tests
when that extra is available.

It materializes index columns before upsert and explicitly converts UUID values
to strings for the SQLite adapter. The database file persists after the function
closes its connection.

`DataSource.create_duckdb()` (and `get_or_create_duck_db()`) creates a local
source descriptor. It makes no platform call and does not register a catalog
resource. Its stable UID derives from the resolved storage directory and optional
host discriminator. Selecting a local source with `SessionDataSource.set_local_db`
never prunes catalog entries or drops files/tables to reconcile them implicitly.

Low-level local adapters can be used offline. Updater workflows that use catalog
identity and registered table bindings still require those prerequisites; a local
source descriptor does not make the hosted migration workflow available offline.
The local API's fixture provider currently accepts loopback PostgreSQL-compatible
sources, not these file adapters.

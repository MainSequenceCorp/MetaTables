# Tutorial: from recorded prices to a readable table

Build a small data pipeline with the MetaTables Python client. You will define
three table contracts, load recorded prices, calculate daily
returns, and read the result without running a producer.

The complete code is in [examples/tutorial](../examples/tutorial/README.md).
Run commands from the MetaTables repository root in the Python environment where
[MetaTables and the compatible SDK](installation-and-connection.md) are installed.
The sample contains recorded SPY, QQQ, and IWM prices; a symbol is simply the key
identifying one instrument. No market-data service is needed for this exercise.

## 1. Preview the data

```bash
python -m examples.tutorial preview
```

This command needs no API connection. Expect `Recorded prices: 69 rows` and
`Daily returns: 66 rows`, followed by the final observations. There are 23 trading
dates per symbol. A return needs a preceding price, so each symbol has 22 returns.

[frames.py](../examples/tutorial/frames.py) loads the unchanged
[recorded CSV](../examples/tutorial/data/yahoo_spy_qqq_iwm_2026-06-15_2026-07-17.csv)
and calculates each symbol's change independently:

```python
from examples.tutorial.frames import daily_returns, recorded_prices

prices = recorded_prices()
returns = daily_returns(prices)
print(returns.head())
```

A daily return is `current_adjusted_close / previous_adjusted_close - 1`.
A value of `0.01` represents a 1% change. The first observation has no return.
The sample is finite: rerunning it does not fetch newer market observations.

## 2. Understand the three contracts

Read [tables.py](../examples/tutorial/tables.py):

| Model | One row represents | Meaning |
| --- | --- | --- |
| `Asset` | One symbol | A stable instrument UID, ticker, and display name. |
| `DailyClose` | One UTC trading day + symbol | A recorded adjusted closing price. |
| `DailyReturn` | One UTC trading day + symbol | A change calculated from successive prices. |

`Asset` extends `PlatformManagedMetaTable`. The two observation tables extend
`PlatformTimeIndexMetaTable` and declare `__index_names__ = ["time_index", "symbol"]`.
This coordinate is their row grain. Their SQLAlchemy foreign keys reference the
unique `Asset.symbol`, and the time-index mixin creates a unique index over the
full grain. Their `1d` cadence describes daily observations; it does not promise
rows on weekends or holidays.

All three have descriptions, documented columns, explicit physical names, and
logical identifiers under `metatables_market_tutorial`. A logical identifier
finds a catalog resource; the catalog UID authorizes requests; the physical table
name identifies database storage. These are distinct values.

The in-memory frames use the same grain as a pandas MultiIndex, with `time_index`
first and dtype `datetime64[ns, UTC]`. `adjusted_close` and `daily_return` are
payload columns, not index dimensions.

## 3. Application schema prerequisite

Start the [local API](../operations/local-runtime.md) from this checkout, and use
the same API URL, private local token, and SDK login in the tutorial shell. SQLite
stores both catalog and rows; an unregistered branch such as `test` works. A
hosted API uses the same commands with its configured source and permissions.

```bash
export METATABLES_API_URL=http://127.0.0.1:18473
```

In Settings, check the runtime DataSource and explicitly choose **Run MetaTables
migrations**, or select an already initialized database. Startup does not migrate.
These are system migrations only. The tutorial's application migrations run
through a deployment-approved provider inside the API in both modes:

```bash
python -m examples.scripts.setup_metatables --development-client .local/development-client.json
```

Omit `--development-client` to use hosted deployment discovery. The API deployment
must install `examples.tutorial.migrations` and enable its `market-tutorial` alias
in `application_migration_providers`; the developer checkout already does so.
The script reserves missing catalog bindings, applies outstanding Alembic revisions,
and finalizes tables. It does not seed rows or run producers and receives no DB connection.

The [provider](../examples/tutorial/migrations/__init__.py),
[registry](../examples/tutorial/migrations/registry.py), and
[initial revision](../examples/tutorial/migrations/versions/metatables_market_tutorial/0001_create_market_tutorial_tables.py)
are the reviewed code executed by the API. Review them alongside
[the migration boundary](define-and-migrate-tables.md). Every `seed`, `update`, and
`read` command runs migration setup first, requiring Writer access to each existing
provider table. VS Code launches also use `--prepare-data` to seed and run producers
before reading. An independent `TimeIndexTableRef` reader needs Reader access only
and does not run setup. Preview works immediately without an API.

## 4. Seed the instrument table

```bash
python -m examples.tutorial seed
```

Expect the three instrument rows. [operations.py](../examples/tutorial/operations.py)
resolves the `Asset` catalog resource, compiles a SQLAlchemy insert for the API-advertised dialect with
bound values, and declares write access to that table's UID. Its physical target
comes from the returned resource. Repeating the command updates display names and
preserves instrument identity without inserting duplicate symbols.

Seed first because the price and return tables' foreign keys require those symbols.

## 5. Run the connected updaters

```bash
python -m examples.tutorial update
```

[updaters.py](../examples/tutorial/updaters.py) contains two producers:

1. `RecordedPrices` loads fixture prices newer than its last stored observation.
2. `DailyReturns` declares the price producer in `dependencies()`, reads its
   published table, calculates per-symbol returns, and emits only new results.

The root producer's `run()` updates its dependency first. Both constructors use
explicit `config` and `output_table` values. The tables must already be migrated;
the client resolves their active bindings when constructing a producer in a new
process. An unbound or inaccessible table is an error, not permission to create it.

Configuration fields participate in update identity. The return producer's
`price_table` field identifies its upstream storage. The example's
`hash_namespace="market-tutorial"` separates producer identities; it does **not**
create separate output tables. Use the dedicated tutorial tables for this exercise.

Expect `"completed": true` and an update hash. A fresh run writes 69 prices and
66 returns. Repeating it against the completed sample emits no newer observations.
The return calculation reads this small sample's full price history before
filtering new output, so it retains the preceding price at the incremental
boundary. Large datasets should read only the history needed for their calculation.

## 6. Read the result independently

```bash
python -m examples.tutorial read --symbol SPY
```

The reader resolves the published table by logical identifier and selects one
symbol. It does not construct or execute either updater:

```python
from metatables import TimeIndexTableRef
from examples.tutorial.tables import RETURN_IDENTIFIER

reference = TimeIndexTableRef.from_identifier(RETURN_IDENTIFIER)
frame = reference.get_df_between_dates(
    start_date="2026-06-15T00:00:00Z",
    dimension_filters={"symbol": ["SPY"]},
    columns=["daily_return"],
)
```

On the complete sample, SPY has 22 return rows ending July 17. The command displays
the last six. The caller still needs view access even though the reader does not
know how to produce the data.

## Verify or adapt the example

```bash
python -m pytest -q tests/examples/test_tutorial.py tests/e2e/test_sqlite_runtime.py
python -m scripts.test_postgresql -q tests/examples/test_tutorial.py
```

The tests check fixture counts, per-symbol calculations, incremental boundaries,
UTC precision, provider scope, and the immutable migration on temporary SQLite.
The SQLite API test exercises real loopback HTTP, the migrated catalog, deployment-approved application migrations, seeding, producers, and independent reads.
It also verifies that the public migration connection path stays blocked. It stubs SDK identity
while forbidding platform physical credentials and PostgreSQL connections.
Two complete runs preserve 3 assets, 69 prices, and 66 returns. The PostgreSQL
run additionally verifies hosted-dialect schema, uniqueness, and foreign keys.

To build your own pipeline, keep the same contract → migration → seed → producer
→ reader workflow. Replace the recorded-data loader with your data source and
choose your own physical names, identifiers, grain, and configuration.

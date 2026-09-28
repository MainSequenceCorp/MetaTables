# Tutorial: from recorded prices to a readable table

Build a small data pipeline with the MetaTables Python client. You will define
three tables, migrate them through the API, load recorded prices, calculate daily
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

## 3. Migrate the tables

The remaining steps use a configured MetaTables API. Use a development
CodeRepository branch with an SDK-resolved Environment and writable PostgreSQL
DataSource, plus the catalog permissions and migration capabilities described in
the [managed-table guide](define-and-migrate-tables.md). Point the client at that API:

```bash
export METATABLES_API_URL=https://your-metatables-api.example
```

The standalone Python commands need SDK authentication available in their shell
or runtime. For an interactive SDK login, `mainsequence login --export` supplies
the shell export lines; apply those lines in the shell that runs this tutorial.
Keep their credential values private. Repository/branch context comes from the
SDK's configured checkout. The MetaTables API URL is configured independently.

The example includes a [provider](../examples/tutorial/migrations/__init__.py),
a [registry](../examples/tutorial/migrations/registry.py) selecting exactly these
three models, and a complete [initial revision](../examples/tutorial/migrations/versions/metatables_market_tutorial/0001_create_market_tutorial_tables.py).
Read that revision, then run:

```bash
metatables migrations upgrade --provider examples.tutorial.migrations:migration head
metatables migrations current --provider examples.tutorial.migrations:migration
```

Expect revision `0001`. Upgrade reserves the provider registry and table catalog
rows, applies the physical schema, finalizes them, and binds their metadata.
`current` may resolve a registry and obtain migration credentials. The provider's
Alembic version table is a fourth physical table used for migration bookkeeping.
Do not call model `.register()` or `Base.metadata.create_all()` as an alternative
to this catalog-aware workflow.

Later schema changes need a new revision; the included revision is a fixed schema
snapshot, so changing today's models cannot rewrite its historical meaning.

## 4. Seed the instrument table

```bash
python -m examples.tutorial seed
```

Expect the three instrument rows. [operations.py](../examples/tutorial/operations.py)
resolves the `Asset` catalog resource, compiles a SQLAlchemy PostgreSQL insert with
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
python -m pytest -q tests/examples/test_tutorial.py
python -m scripts.test_postgresql -q tests/examples/test_tutorial.py
```

The tests check fixture counts, per-symbol calculations, incremental boundaries,
UTC precision, provider scope, and the immutable migration on temporary SQLite.
The PostgreSQL run also checks migration/schema agreement, repeatable seeding,
foreign keys, unique observation coordinates, and stored results. Identity and
API deployment remain prerequisites for the network commands above; local tests
do not establish their availability.

To build your own pipeline, keep the same contract → migration → seed → producer
→ reader workflow. Replace the recorded-data loader with your data source and
choose your own physical names, identifiers, grain, and configuration.

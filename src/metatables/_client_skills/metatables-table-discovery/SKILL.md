---
name: metatables-table-discovery
description: "Find existing MetaTables and time-index tables, and write the table descriptions, labels and column metadata that make tables findable. Authoritative for every description, label and column `info` authored on MetaTables SQLAlchemy models in consuming applications. Excludes API/server changes, client-library implementation and table storage design."
---

# Finding tables and writing findable metadata

What you write on a model is what people and agents read to find a table: its
identifier, description, labels, namespaces, time index and cadence, and every
column's name, type, label, description and logical name. In a deployment that runs
Auto Ontology, the table and column descriptions are also sent there, where search and
question answering use them.

This skill is authoritative for descriptions, labels and column metadata. Other
MetaTables skills defer to it. Storage design (physical names, grain, foreign
keys, indexes) stays with the [table skill](../metatables-meta-tables/SKILL.md);
schema evolution with the [migrations skill](../metatables-migrations/SKILL.md).

## Part 1: Find a table

Look before writing code that reads data the user describes in words, and before
authoring a new table. Reusing a table beats creating a near-duplicate.

Send the lookup directly. Never use a search as a readiness probe. Follow
[hosted requests](../metatables-hosted-requests/SKILL.md) for cold starts and
deadlines. Surface a timeout separately from a successful search with no hits.

To find a table, filter the catalog. `filter_by_body` sends the filters as
JSON and returns visible table definitions. To read rows from a table you
already have, call `table.read_rows(...)` directly.

```python
from metatables import MetaTable

tables = MetaTable.filter_by_body(namespace="ledger")        # by namespace or label
hits = MetaTable.column_search("clean_price")                 # by column name
```

```bash
metatables meta-table column-search clean_price
metatables time-index-table column-search price --filter namespace=vendor
```

- `column_search` matches part of a column name. Try the words likely to appear in
  names: `price`, `yield`, `isin`.
- Read each candidate's `description` and columns to confirm the grain, the time
  index, the cadence and the units before using it.
- Results contain only tables you can read. When the data surely exists but nothing
  matches, ask the user for the owner or identifier. Do not create a duplicate table.

Search by description, business term or plain question exists only where the API is
deployed with Auto Ontology: ask the MetaTables Analyst, or use the Admin. Without it
the API answers `ontology_not_deployed`; say so instead of guessing.

## Part 2: Write findable metadata

These rules apply to every `PlatformManagedMetaTable`,
`PlatformTimeIndexMetaTable` and externally registered SQLAlchemy model.

| Readers see | Write it in |
| --- | --- |
| Table description | `__metatable_description__` |
| Labels | `__metatable_labels__` |
| Identifier | `__metatable_identifier__` |
| Namespaces | `__metatable_namespace__`, `__metatable_namespaces__` |
| Column label, description, logical name | `mapped_column(..., info={"label": ..., "description": ..., "logical_name": ...})` |
| Time index and cadence | `__time_index_name__`, `__index_names__`, `__cadence__` |

Use only these attributes. Do not put metadata in SQLAlchemy `comment=` or `doc=`:
they are fallbacks for imported tables, and `info` wins over them.

### Table description

Required on every table. One to three sentences, at most 500 characters, in
English, in this order:

1. **Grain.** What one row is: "One row per ISIN per valuation date."
2. **Subject.** The plain English words a searcher would type, then the domain or
   vendor terms: "End-of-day prices and yields of Mexican government bonds (M
   Bonos, Udibonos and CETES)". Always include the plain English noun even when a
   vendor term is standard: a search matches the words as written, and "Bonos"
   does not match "bond".
3. **Source and coverage.** Who produces it and from what: "from the vendor's daily
   price vector".
4. **Timing,** for time-index tables: when rows arrive, in words: "published after
   the Mexican market close".

Never:

- start with "Table of", "This table contains" or "Data for";
- repeat the identifier, the physical name or the column list;
- name another table. Say what the related thing is ("the asset each valuation
  belongs to"). A table name in prose can reveal a table the reader may not see;
- write placeholders (TBD, Unknown, n/a), ticket numbers, people's or customers'
  names, credentials or URLs carrying tokens;
- describe implementation: updater classes, hashes, Alembic.

### Columns

Every column gets `info` with `label` and `description`, including the primary
key, the time index and the identity dimensions.

- `label`: one to four words, sentence case, no units: `"Clean price"`.
- `description`: one sentence giving the meaning plus whatever a reader needs to
  use the value correctly:
  - unit, currency or scale: "per 100 of nominal", "in MXN", "in percent: 5.25
    means 5.25%";
  - identifier scheme: "ISIN", "Main Sequence asset UID";
  - allowed values of a code: "M Bono, Udibono or CETE";
  - for times, which moment and timezone: "valuation business day at 00:00 UTC";
  - what null means, when the column is nullable;
  - the sign convention, where one applies.
- Foreign-key columns describe what the referenced thing is, never the referenced
  table's name.
- Name new columns in full snake_case words (`clean_price`, not `cln_px`), so a
  search for the word finds the column.
- `logical_name` only when the physical name is an abbreviation or vendor code you
  cannot change, typically on an external table: a column `ytm` gets
  `info={"logical_name": "yield_to_maturity", ...}`.

### Labels

- Two to six labels, lowercase and hyphenated: `fixed-income`.
- Draw them from these facets: domain or asset class (`fixed-income`, `fx`,
  `equities`, `accounting`), geography (`mexico`, `global`), data kind (`prices`,
  `reference-data`, `positions`, `transactions`, `risk`), and source (`vendor`,
  `central-bank`) when the source is not the namespace.
- Reuse labels you see on existing tables instead of creating
  near-duplicates (`fixed_income` next to `fixed-income`).
- Do not repeat the namespace or the cadence as a label.

### Identifier and namespace

- `__metatable_identifier__` is `<namespace>.<concept>` in full words:
  `vendor.mx_sovereign_bond_prices`. It is identity and never changes after the
  table is published.
- `__metatable_namespace__` is the owning application or source, not a SQL schema.
  Its description (one or two sentences about the application or source) is
  written once by someone with `editor` on the namespace; do not repeat it in table descriptions.
- A table can be in further namespaces, listed in `__metatable_namespaces__`. The
  `namespace` filter matches a table that
  is in that namespace, and `table.namespace_names` lists them all. See the
  [migrations skill](../metatables-migrations/SKILL.md#namespaces-of-a-table).

### Time-index tables, in addition

- The grain sentence matches `__index_names__`: `["time_index", "isin"]` → "One
  row per ISIN per valuation date."
- Declare `__cadence__` whenever the interval is stable.
- The time index column's description says which moment it is (observation,
  valuation, publication or effective date), its timezone and, for daily data,
  the day convention.

### Example

```python
from datetime import datetime

from sqlalchemy import DateTime, Float, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformTimeIndexMetaTable, schema_table_name


class Base(DeclarativeBase):
    metadata = MetaData()


class SovereignBondPrice(PlatformTimeIndexMetaTable, Base):
    __tablename__ = schema_table_name("vendor", "mx_sovereign_bond_prices")
    __metatable_namespace__ = "vendor"
    __metatable_identifier__ = "vendor.mx_sovereign_bond_prices"
    __metatable_description__ = (
        "One row per ISIN per valuation date. End-of-day prices and yields of "
        "Mexican government bonds (M Bonos, Udibonos and CETES) from the vendor's "
        "daily price vector, published after the Mexican market close."
    )
    __metatable_labels__ = ["fixed-income", "mexico", "prices"]
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "isin"]
    __cadence__ = "1d"

    time_index: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        info={"label": "Valuation date",
              "description": "Business day the prices apply to, at 00:00 UTC."},
    )
    isin: Mapped[str] = mapped_column(
        String(12), nullable=False,
        info={"label": "ISIN", "description": "ISIN of the bond."},
    )
    instrument_type: Mapped[str] = mapped_column(
        String(16), nullable=False,
        info={"label": "Instrument type",
              "description": "Bond family: M Bono, Udibono or CETE."},
    )
    clean_price: Mapped[float] = mapped_column(
        Float, nullable=False,
        info={"label": "Clean price",
              "description": "Price excluding accrued interest, per 100 of nominal, in MXN."},
    )
    dirty_price: Mapped[float] = mapped_column(
        Float, nullable=False,
        info={"label": "Dirty price",
              "description": "Clean price plus accrued interest, per 100 of nominal, in MXN."},
    )
    yield_to_maturity: Mapped[float | None] = mapped_column(
        Float, nullable=True,
        info={"label": "Yield to maturity",
              "description": "Annual yield to maturity in percent; null when the vendor publishes no yield."},
    )
```

### When metadata changes

The model is the source of truth. Edit the model and run `metatables migrations
upgrade`: its catalog sync updates the description, labels and column metadata of
tables that already exist. A metadata-only change needs no Alembic revision.
Re-run the registration of an external table after changing its model. Do not
`patch` the description of a table that has a model; the next sync replaces it.
Use `table.patch(description=..., labels=[...])` only for imported tables with no
model.

## Validation

Before finishing, check every table and column you authored against Part 2:
four-part description, two to six labels, `label` and `description` on every
column. After `metatables migrations upgrade`, find each new table with
`column_search` on one of its column names. State whether you ran that or only
checked the model.

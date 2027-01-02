---
name: metatables-meta-tables
description: "Build and query application tables through the installed MetaTables Python client. Explains every attribute of a MetaTable or time-index table model, with a complete example: table name, description, concept name, example queries, identifier, namespace, labels, columns, time index, cadence, indexes, foreign keys and encrypted columns. Authoritative for all of them. Also covers external registration and governed SQL in consuming applications. Excludes client-library implementation, API/server changes and repository tooling."
---

# Building and querying MetaTables

## Client scope

Apply this skill to applications that consume the installed `metatables` Python
client. It covers application-facing models and workflows. Client-library
implementation, this repository's development/release tooling, and API internals
have separate ownership.

The `metatables/examples/` files named in this skill ship inside the installed package;
`python -c "import metatables.examples as e; print(e.__path__[0])"` prints their folder.

For application development and mutation tests, use the
[local development skill](../metatables-local-development/SKILL.md) to select and
verify local SQLite before writing, then return to the intended environment after
verification within the requested scope.

Use the installed `metatables` client. The API catalog resource, the client
resource model, and a SQLAlchemy authoring class have different responsibilities.
Import every name from `metatables` itself (`from metatables import MetaTable`). The
modules under it, such as `metatables.client.endpoint` or `metatables.models.meta_table`,
are internal and move between releases.
Read [Architecture and glossary](https://mainsequencecorp.github.io/MetaTables/concepts/architecture/) and
[Table contracts and lifecycle](https://mainsequencecorp.github.io/MetaTables/concepts/table-contracts-and-lifecycle/) before choosing a workflow.

For actual endpoint support, consult [Supported capabilities](https://mainsequencecorp.github.io/MetaTables/reference/capabilities/). Do not
infer API support from the presence of an inherited client method. Platform
identity and Git source facts use SDK imports. Send the actual table operation
directly. Follow [hosted requests](../metatables-hosted-requests/SKILL.md) for
automatic wake, caller deadlines and timeout handling. Never probe for readiness
first. Hosted discovery is automatic. An explicit `METATABLES_API_URL` is only
for loopback development. The API selects the effective DataSource. See
[Install and connect](https://mainsequencecorp.github.io/MetaTables/client/installation-and-connection/). Local development runs the same API
with SQLite behind it; ordinary clients never open local table files. Local
workspaces use one persistent SQLite database for system and user tables per
checkout; Git branches share it.
A hosted API's deployment declares and initializes its runtime DataSource; Local
Settings explicitly initializes or selects the SQLite file. Startup never runs
Alembic. See [Initialize and upgrade the runtime database](https://mainsequencecorp.github.io/MetaTables/operations/catalog-migrations/).

## Authoring decisions

Establish row meaning, ownership, DataSource, physical schema/name, namespace,
concept name, time grain if any, and foreign-key targets from the task and
existing models. Clarify only unresolved choices that materially change the
contract. Preserve the user's existing authorization and scope.

- Managed application tables use `PlatformManagedMetaTable` or
  `PlatformTimeIndexMetaTable` and the migration-provider workflow. Use the
  [migrations skill](../metatables-migrations/SKILL.md) for creation and
  evolution.
- Existing externally owned tables use `register_external_sqlalchemy_model` with
  their actual physical binding. Registration does not create the physical table;
  see [Import existing tables and views](https://mainsequencecorp.github.io/MetaTables/client/register-existing-tables/) and `metatables/examples/external_table.py`.
- `backend_managed` is a separate low-level API provisioning intent. Do not use it
  as a substitute for ordinary managed application-table migrations.

A UID is catalog identity. An optional identifier is unique in the connected catalog.
A physical binding is DataSource + schema + table name. A namespace is a schema of the
database, and a role on it applies to every table in it. Contract hashes
are fingerprints, not table identity. See [Identity and scope](https://mainsequencecorp.github.io/MetaTables/concepts/identity-and-scope/).

## Build a table: every attribute

This section has every attribute you write on a model. The tables in the example are made
up; the attributes are all real.

```python
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable, PlatformTimeIndexMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


# An ordinary table.
class Stock(PlatformManagedMetaTable, Base):
    __tablename__ = "stock"
    __metatable_description__ = (
        "One row per stock. US stocks and exchange-traded funds that can be traded at Acme, "
        "from Acme's list of assets."
    )
    __metatable_concept_name__ = "Acme Stock"
    __metatable_namespace__ = "acme_connectors"
    __metatable_labels__ = ["equities", "us", "reference-data"]

    symbol: Mapped[str] = mapped_column(
        String(32), primary_key=True,
        info={"label": "Symbol", "description": "Ticker of the stock on its US exchange."},
    )
    exchange: Mapped[str] = mapped_column(
        String(16), nullable=False, index=True,
        info={"label": "Exchange", "description": "US exchange that lists the stock: NYSE, NASDAQ or ARCA."},
    )


# A table with time.
class DailyStockPrice(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "daily_stock_price"
    __metatable_description__ = (
        "One row per stock per US trading day. Daily closing and average prices of US stocks and "
        "exchange-traded funds, from Acme's market data, adjusted for splits and dividends. "
        "Each day's row is written after the US market closes."
    )
    __metatable_concept_name__ = "Acme Daily Stock Price"
    __metatable_namespace__ = "acme_connectors"
    __metatable_labels__ = ["equities", "us", "prices"]
    __metatable_example_queries__ = [
        {
            "name": "What was each stock's last closing price?",
            "description": "The latest daily close per stock, adjusted for splits and dividends.",
            "sql": (
                "SELECT DISTINCT ON (symbol) symbol, time_index, close "
                "FROM acme_connectors.daily_stock_price ORDER BY symbol, time_index DESC"
            ),
        }
    ]
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "symbol"]
    __cadence__ = "1d"

    time_index: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        info={"label": "Trading day", "description": "US trading day the prices apply to, at 00:00 UTC."},
    )
    symbol: Mapped[str] = mapped_column(
        ForeignKey("acme_connectors.stock.symbol"), nullable=False,
        info={"label": "Symbol", "description": "Ticker of the stock the prices belong to."},
    )
    close: Mapped[float] = mapped_column(
        Float, nullable=False,
        info={"label": "Close", "description": "Closing price of the day, in USD per share."},
    )
    # Acme's own short name for this column, so it needs a logical_name.
    vw: Mapped[float | None] = mapped_column(
        Float, nullable=True,
        info={
            "label": "Average price",
            "logical_name": "volume_weighted_average_price",
            "description": "Average price weighted by volume, in USD per share; null on a day without trades.",
        },
    )
```

`metatables/examples/tables.py` is a second example, tested with the package.

| Write | When | What it is |
| --- | --- | --- |
| `__tablename__` | Always | The table's name in its namespace: the concept, such as `sales_order`; see [Table name](#table-name) |
| `__metatable_description__` | Always | What one row is, in words people search for |
| `__metatable_concept_name__` | Always | The name people use for what the table holds; see [Concept name](#concept-name) |
| `__metatable_namespace__` | Always | The application or source that owns the table: its schema in the database; see [Namespace](#namespace) |
| `__metatable_labels__` | Always | Two to six labels to find it by |
| `__metatable_example_queries__` | Optional | Questions about the table with the SQL that answers them; see [Example queries](#example-queries) |
| `__time_index_name__` | Always, on tables with time | The time column |
| `__index_names__` | Always, on tables with time | The columns that identify a row, time first |
| `__cadence__` | On tables with time, when the interval is stable | How often rows come: `1m`, `5m`, `1h`, `1d`, `1w`, `1mo`, `1q` or `1y`, with any number |
| `__storage_layout__` | Rarely, on tables with time | A shorter name for the lookup index |
| `__table_args__` | Optional | SQLAlchemy's own: more indexes and constraints. Never `schema`: the namespace sets it |
| `info` on each column | Always | `label` and `description`; `logical_name` only for an abbreviated column |
| `EncryptedString` as a column's type | For secrets | See [Secrets in columns](#secrets-in-columns-application-encrypted-columns) |
| `__metatable_identifier__` | Not on new tables | The older second name; see [Identifier](#identifier) |

The client refuses a model without a table name or a namespace. Nothing warns you when another one is missing, so check them yourself. The worst one to forget
is `__index_names__`: time alone then identifies a row, and the table can hold only one stock
per day.

Do not write:

- `__metatable_provisioning__` and `__metatable_introspect__`. They belong to low-level API
  provisioning, not to tables that migrations create.
- `__metatable__`, `__metatable_uid__`, `__metatable_data_source_uid__`,
  `__metatable_physical_schema__`, `__metatable_physical_table_name__` and
  `__time_index_meta_table__`. MetaTables fills them in.
- `__identity_dimensions__` and the `__dynamic_table_...__` names. They are other spellings of
  the time attributes that the client still reads.
- Metadata in SQLAlchemy `comment=` or `doc=`. They are fallbacks for imported tables, and
  `info` wins over them.

Before authoring a new table, search for an existing one with the
[table discovery skill](../metatables-table-discovery/SKILL.md).

### Table name

`__tablename__` is the concept, such as `sales_order`. The namespace says whose table it is, so
the application is not in the name:

```python
__tablename__ = "sales_order"
__metatable_namespace__ = "erp"  # erp.sales_order
```

- A module is part of the concept when the bare word would be unclear: `sales_order` and
  `purchasing_order`, not two tables that are both an "order".
- Write full words with underscores: `market_cap`, not `mktcap`, and `asset_category`, not
  `AssetCategory`.
- Do not repeat the namespace: `account_details` in `acme_connectors`, not `acme_account_details`.
- At most 63 characters, lowercase letters, digits and underscores.
- Write it by hand. Never build it from the identifier, the description or the concept name:
  those can change, and the table name must not.

Some tables cannot follow it: tables you do not own keep their owner's names, and a library may
generate the names of the tables it creates for each project. For tables that already exist
with another name, ask the user, as the
[concept names skill](../metatables-concept-names/SKILL.md#4-ask-the-user-whether-to-rename-old-tables)
says.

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
- repeat the concept name, the table name or the column list;
- name another table. Say what the related thing is ("the asset each valuation
  belongs to"). A table name in prose can reveal a table the reader may not see;
- write placeholders (TBD, Unknown, n/a), ticket numbers, people's or customers'
  names, credentials or URLs carrying tokens;
- describe implementation: updater classes, hashes, Alembic.

### Concept name

`__metatable_concept_name__` is the name people use for what the table holds, such as
`Sales Order`, directly below the description.

**Every table gets one.** That includes a table that mostly serves the application, such as a job
log, sync runs, audit events or settings. People ask about those too: "Who changed this order?"
or "Did last night's job fail?"

```python
# The columns are left out here.
class SalesOrder(PlatformManagedMetaTable, Base):
    __tablename__ = "sales_order"
    __metatable_namespace__ = "erp"
    __metatable_description__ = "One row per customer order, from quotation to delivery."
    __metatable_concept_name__ = "Sales Order"


class SalesAuditEvent(PlatformManagedMetaTable, Base):
    __tablename__ = "sales_audit_event"
    __metatable_namespace__ = "erp"
    __metatable_description__ = "One row per change to a customer order: who made it, and when."
    __metatable_concept_name__ = "Sales Order Change"


class JobLog(PlatformManagedMetaTable, Base):
    __tablename__ = "job_log"
    __metatable_namespace__ = "erp"
    __metatable_description__ = "One row per run of a background job, with its result."
    __metatable_concept_name__ = "Job Run"
```

**The name is never made up for you.** Where Auto Ontology runs beside the API, each deployment
creates or updates the concept there from what the table declares. For a table without a name,
MetaTables sends no concept, and nothing warns about it. Agents that use Auto Ontology then:

- **are usually not told how to join it**, even when its foreign keys are declared. See
  [Relationships between concepts](#relationships-between-concepts);
- **find it less easily**: a search by meaning returns mostly concepts, and only a few tables
  without one.

Auto Ontology has an AI step of its own, off by default. When it is on, it drafts a concept for a
table without one, with a name the AI chose.

**The one exception** is a library class that each project turns into its own table. Every project
would inherit the same name, and only the first would be accepted. Leave it out there, and write
it on the project's own class.

Rules for the name:

- Write it for people: singular, with spaces and capitals. Not `erp_sales.order`.
- Tables of one project that hold the same thing get the same name and become one concept.
  Tables that hold different things need different names: a log of changes to orders is a
  `Sales Order Change`, not a `Sales Order`.
- Two projects cannot use the same name: `Acme Order` and `Globex Order`, not `Order`.
- There is no separate description for it. The table's description is used.

The code does not contain the name people use, so propose one and let the user decide. The
[concept names skill](../metatables-concept-names/SKILL.md#6-write-the-concept-names) has the
rules with examples, and a check for clients that are too old to have the attribute.

### Relationships between concepts

A foreign key is also the relationship between two concepts. Nothing else declares it: where Auto
Ontology runs beside the API, each deployment sends it. Agents use it to know how two things are
connected and which columns to join.

```python
# The other columns are left out here.
class Customer(PlatformManagedMetaTable, Base):
    __tablename__ = "customer"
    __metatable_namespace__ = "erp"
    __metatable_description__ = "One row per company or person that buys from us."
    __metatable_concept_name__ = "Customer"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class SalesOrder(PlatformManagedMetaTable, Base):
    __tablename__ = "sales_order"
    __metatable_namespace__ = "erp"
    __metatable_description__ = "One row per customer order, from quotation to delivery."
    __metatable_concept_name__ = "Sales Order"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    customer_id: Mapped[int] = mapped_column(  # Sales Order -> Customer
        ForeignKey("erp.customer.id"), nullable=False, index=True,
        info={"label": "Customer", "description": "Customer who placed the order."},
    )
```

- **Declare every foreign key.** A column that holds another table's key without `ForeignKey` is
  only a number or a text: no relationship is sent, and nothing warns about it.
- **Say what the relationship means** in the column's description: "Customer who placed the
  order", not "Customer id". With two foreign keys to the same table, such as the customer who
  orders and the one who pays, the descriptions tell them apart.
- **Both tables need a concept name.** Otherwise Auto Ontology gets the foreign key between the
  tables, but the concepts are not linked, and its agent is not told how to join them. That
  includes a table that only connects two others: `erp.sales_order_product` is an
  `Ordered Product`.
- **Point to the table that owns the key.** A foreign key to a column that is itself a foreign key
  does not link the concepts. Neither does one between two tables of the same concept.
- **Another project's table** must already be in Auto Ontology, with its concept. If it is not, a
  later deployment of this project sends the relationship.

### Example queries

`__metatable_example_queries__` is a list. Each example has exactly `name`, `description` and
`sql`, all filled in. Auto Ontology uses them as models when it writes SQL for a question.

- `name` is the question, as a person asks it. No two examples can have the same name or the
  same SQL, also across projects.
- `sql` is the full PostgreSQL query, with the namespace and table name written out, as in
  `FROM erp.sales_order`. Nothing is filled in, and
  an example with an unknown table or column is refused and logged.
- Run the SQL before you write it here. When a table is renamed, change the SQL too.
- Write one for what the columns do not show, such as how to get the latest row per stock. Leave
  them out where the question is obvious.

An example removed from the code is removed from Auto Ontology by the next deployment.

### Identifier

Do not write `__metatable_identifier__` on a new table. It gets its namespace and table name as
identifier, such as `erp__sales_order`. Find a table with
`MetaTable.get(namespace="erp", physical_table_name="sales_order")`, which works on every engine.

Older tables have one, unique in the connected catalog, and code may still find them by it. Leave
it until the [concept names skill](../metatables-concept-names/SKILL.md#7-remove-the-identifier)
says it can go. Migrations ignore a changed identifier on a table that exists, without a warning.

There is one use left: a new table that has most columns of a table you removed from the models
without dropping it. The migration takes it for a renamed one and stops. If both must stay, an
identifier on the new model says that it is another table.

### Namespace

`__metatable_namespace__` is the owning application or source. It is a schema of the database,
and a role on it applies to every table in it. A table is in exactly one.

- Write it on the application's abstract base class, so that every table has it.
- Lowercase letters, digits and underscores, at most 63 characters. `acme-connectors` is read as
  `acme_connectors`; write the second. Names that an engine or MetaTables uses itself, such as
  `public` and `auto_ontology`, are refused.
- Models and revisions are the same on every engine. PostgreSQL and SQL Server store
  `erp.sales_order`, MySQL uses a database `erp`, and local SQLite has one file with the table
  `erp__sales_order`.
- In SQL you write by hand, take the name from the model: `f"SELECT ... FROM
  {SalesOrder.sql_name()}"`. It is `erp.sales_order` when hosted and `erp__sales_order` on SQLite.
  SQL that contains either name itself runs only on that kind of engine. Always name the
  namespace; a short name is not looked up in it.
- To share some of an application's tables with a Team, put them in a namespace of their own. See
  the [migrations skill](../metatables-migrations/SKILL.md#namespace-of-a-table).
- Its description (one or two sentences about the application or source) is written once by
  someone with `editor` on the namespace; do not repeat it in table descriptions.

### Labels

- Two to six labels, lowercase and hyphenated: `fixed-income`.
- Draw them from these facets: domain or asset class (`fixed-income`, `fx`,
  `equities`, `accounting`), geography (`mexico`, `global`), data kind (`prices`,
  `reference-data`, `positions`, `transactions`, `risk`), and source (`vendor`,
  `central-bank`) when the source is not the namespace.
- Reuse labels you see on existing tables instead of creating
  near-duplicates (`fixed_income` next to `fixed-income`).
- Do not repeat the namespace or the cadence as a label.
- For an external table, pass them as `labels=[...]` to `register_external_sqlalchemy_model`,
  which does not read the attribute.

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
- Foreign-key columns describe what the referenced thing is to this row ("Customer who
  placed the order"), never the referenced table's name. See
  [Relationships between concepts](#relationships-between-concepts).
- Name new columns in full snake_case words (`clean_price`, not `cln_px`), so a
  search for the word finds the column.
- `logical_name` only when the physical name is an abbreviation or vendor code you
  cannot change, typically on an external table: a column `ytm` gets
  `info={"logical_name": "yield_to_maturity", ...}`.

### Tables with time

Use `PlatformTimeIndexMetaTable`.

- `__index_names__` has time first, then every other column that identifies a row. The
  description's first sentence says the same: `["time_index", "isin"]` → "One row per ISIN per
  valuation date."
- The time column is timezone-aware, and no column in `__index_names__` can be null. Prefer
  `time_index` as its name, for compatibility with updaters.
- The time column's description says which moment it is (observation, valuation, publication or
  effective date), its timezone and, for daily data, the day convention.
- The unique index over `__index_names__` is created automatically. Add only other lookup
  indexes.
- Declare `__cadence__` whenever the interval is stable. Changing or removing it needs no
  revision: the next `migrations upgrade` stores what the model declares, and removing it
  clears the stored cadence (client and API 0.1.74 or later; deploy the API first).

The default storage layout names its lookup index by joining the identity
columns (`__index_names__[1:]`) with `_`. MetaTables never shortens that name: if
it exceeds 63 characters, registration raises and names the model. Declare an
explicit `__storage_layout__` with a short `secondary_indexes[0].name` (at most
59 characters, leaving room for the `_idx` suffix); the other fields must restate
the grain:

```python
__storage_layout__ = {
    "version": 1,
    "time_index": {"name": "time_index"},
    "identity_dimensions": DIMENSIONS,  # __index_names__[1:]
    "index_progress": {"grain": DIMENSIONS},
    "uniqueness": {"columns": ["time_index", *DIMENSIONS]},
    "tail_delete": {"scope_dimensions": DIMENSIONS},
    "secondary_indexes": [{"name": "portfolio_event_lookup", "columns": DIMENSIONS}],
}
```

### Indexes and foreign keys

- Keep foreign keys and indexes in SQLAlchemy metadata: `index=True` on the column, or
  `Index(...)` in `__table_args__`. Alembic renders the physical DDL, and catalog finalization
  reads it back. The client column contract does not itself serialize all of it.
- Name the referenced table with its namespace, as in `ForeignKey("erp.customer.id")`, or use
  `f"{Customer.__table__.fullname}.id"`. It may be in another namespace, on every engine. Do
  not ask users for catalog target UIDs. A foreign key is also the
  [relationship between two concepts](#relationships-between-concepts).
- A name you give an index or constraint yourself should contain the namespace, as in
  `ix__erp__sales_order__code`. Local SQLite has one set of index names for all namespaces, so
  the same short name in two of them fails there.
- Evolve a table through new Alembic revisions. Do not recompute its name from its columns or
  rewrite applied history.

### When metadata changes

The model is the source of truth. Edit the model and run `metatables migrations
upgrade`: its catalog sync updates the description, labels and column metadata of
tables that already exist. A metadata-only change needs no Alembic revision.
Re-run the registration of an external table after changing its model. Do not
`patch` the description of a table that has a model; the next sync replaces it.
Use `table.patch(description=..., labels=[...])` only for imported tables with no
model.

## Secrets in columns: application-encrypted columns

A password, API key, token or similar value that an application stores in a table
is declared with `EncryptedString`, never with `String`
([ADR 0025: Application-encrypted columns](https://mainsequencecorp.github.io/MetaTables/adr/client/0025-application-encrypted-columns/); guide section
"Protect a column with application encryption" in [Define and migrate managed tables](https://mainsequencecorp.github.io/MetaTables/client/define-and-migrate-tables/)).
Table grants decide who reads the row; the Secret decides who reads the value.

```python
api_key: Mapped[str | None] = mapped_column(
    EncryptedString(secret="LEDGER_DATA_KEY"),
    info={"label": "API key", "description": "Key the collector presents to the broker."},
)
```

- `secret` names one Environment Secret per application, reused on every
  protected column of that application. Its value is a keyring; create it once
  with `metatables encryption new-keyring` and store the output as the Secret (in
  Command Center or `mainsequence secrets create LEDGER_DATA_KEY`). The client
  never creates or changes a Secret.
- Grant the Secret to every workload that writes or reads the column, in the
  workflow file (`access.secrets: [{name: LEDGER_DATA_KEY, policy: value_reader}]`).
  Migrations do not need it: the column is `TEXT`, autogenerate renders
  `sa.Text()`, and the key is first needed when a row is written or read.
- Values are encrypted in the application process. The API, the Admin, the
  Analyst, raw SQL and the database only see envelopes (`mt1.<key id>.<...>`), and
  Organization admins are no exception. Compiled statements through the model's
  column, frame uploads and updater writes encrypt; `read_rows`, time-index reads
  and updater inputs decrypt. A process without the Secret gets the row with the
  column sealed and named in `undecrypted_columns`
  (`frame.attrs["undecrypted_columns"]` for frames); a write without it fails, and
  the API refuses plaintext uploads to the column.
- Never filter, join, index or key on the column: every write is a fresh random
  envelope. Where a lookup by the value is needed, store a separate keyed hash in
  another column. Never put the value in a label, description, log or error.
- Rotate with `metatables encryption rotate LEDGER_DATA_KEY`, store the printed
  ring as the Secret's new value, run `metatables encryption re-encrypt --table
  <uid>` per table, then drop the old key from the ring.
- Raw results from `run_query` or `execute_operation` stay sealed;
  `decrypt_values(values, secret=..., table=<physical name>, column=...)` opens one
  column by hand.

## Access rule: Teams for people, branches for workloads

This is part of the MetaTables model, not a preference. Apply it whenever you set up,
repair or explain access:

- **An application's own Jobs, releases and Agents** get their roles from their code
  repository branch. The branch owns the namespace its migration Job creates (`editor`,
  for every workload of the branch, recreated ones included); declare other roles with
  `branch_access` on the migration provider. Nobody grants anything for an application
  to deploy.
- **Another repository's workloads** get a role when an owner of the namespace grants
  their branch: `grant_role(<branch_uid>, "<role>", principal_kind="branch")`, once per
  Environment.
- **People** get roles themselves or through a Team.
- **A Team gives a workload User no role, even when it is a member.** Never add a
  workload User to a Team for a role, and never propose it. A recreated or renamed
  workload gets a new User that is in no Team; its branch does not change. `explain` and
  `access/me` list a Team binding that would have applied to a workload under
  `not_counted`: the fix is a grant to its branch.
- A direct grant to one workload User is only for a workload that must hold a different
  role from the rest of its branch. It has to be granted again after every recreation.
- When a workload is refused (`namespace_access_required`, `table_not_editable`,
  `table_access_required`), the fix is a grant to its branch, which the error names as
  `caller_branch_uid`. Do not grant the `caller_user_uid`.

## Queries and mutations

Read [Query and mutate](https://mainsequencecorp.github.io/MetaTables/client/query-and-mutate/) and `metatables/examples/query.py`. Use
`compile_sqlalchemy_statement` with bound parameters. The request sends SQL and
selects one DataSource; the API executes as the authenticated user, and the
selected database backend enforces the caller's roles (`data_viewer` reads, `data_writer` and above write) on the tables
actually touched. The API does not parse SQL for authorization. The compiler can
resolve DataSource and dialect from the selected runtime; supply both explicitly
for offline compilation. Preserve execution mode, row limits and timeouts.

There is no declared table list: `MetaTableOperationScopeTable`,
`MetaTableOperationScope` and `scope_tables` were intentionally removed. Do not
recreate them, add per-query registration checks, or parse SQL to enforce a client
scope. Use existing physical bindings in SQLAlchemy models. Registration and
schema evolution belong to their lifecycle workflows.

`operation="select"` selects read execution; the other labels select write
execution. The label does not classify the SQL. Database permissions enforce
access; row/time limits and transaction handling remain in the API. Refer to the
query guide for engine-specific statement/batch behavior. Application DDL belongs
to the separate migration-provider workflow.

A write that must change several tables together on SQLite, where `WITH` holds only
`SELECT`, is a statement list: `compile_sqlalchemy_statements([...],
operation=...)` and `MetaTable.execute_transaction(...)`, one API-owned transaction.
Wrap a check in `GuardedStatement(statement, expect_rows=n or "at_least_one",
label=...)`; a miss rolls back and raises `MetaTableTransactionGuardError`. Never
put `COMMIT` or savepoints in a list. PostgreSQL and SQLite only; see the query
guide's "Several statements in one transaction".

Compiled writes keep time-index statistics: the API rebuilds those of each time-index
table a write changed, and `result["index_statistics"]` maps its UID to `rebuilt` or
to why not. Do not follow a compiled delete with `delete_after_date` to refresh them.

Select or return `Uuid` columns typed, not cast to text: compiled `Uuid` results come
back dashed on every engine, while a `CAST` or untyped SQL returns SQLite's stored hex.
Do not reformat uids in the application to paper over engine differences.

To find tables, follow the
[table discovery skill](../metatables-table-discovery/SKILL.md). Legacy convenience
sharing/label actions are not supported API workflows.
Use `get_access`, `grant_role`, `revoke_role`, `allowed_actions` and `explain` on a
table or `Namespace` for roles (`metadata_viewer`, `data_viewer`, `data_writer`,
`editor`, `owner`); `Namespace.create(name)` makes the caller its owner. A role is
granted to a User, a Team or a code repository branch (ADR 0029):
`grant_role(<branch_uid>, "data_viewer", principal_kind="branch")` gives it to every
workload of that branch, never `owner`. Give workloads their roles through their
branch and people theirs through a Team; a Team gives its workload members no role. Each binding has a `grant_source`: `explicit`,
`creator`, `converted`, `declared` by a migration's `branch_access`, or `owning`: the
branch that owns the namespace, which no grant or revoke changes. When the application moved to
another repository, a person who decides the namespace's access moves it with
`Namespace.set_owning_branch(<branch_uid>)`; the old branch loses its role. Registering a table into a missing
namespace also creates it: a person gets `owner`, a workload's branch owns it (`editor`)
(see the [migrations skill](../metatables-migrations/SKILL.md)). A table is in one
namespace, `table.namespace`, and no call changes it: another namespace is a migration. An
imported table's namespace is the schema it is in.
Labels can be changed through the documented table PATCH path. Authorization is owned by the API
catalog; see [Ownership, roles, and inheritance](https://mainsequencecorp.github.io/MetaTables/security/ownership-and-sharing/).

Updater output rollback uses `TimeIndexMetaTable.delete_after_date` with an
inclusive time cutoff and explicit dimension/coordinate scope when appropriate.
A null cutoff requires a scope. Do not replace that workflow with ad hoc SQL.
Deletion/cascade requires `tables.delete` (`editor`), relevant protection checks, and explicit
cascade intent; it is not an administrator-role bypass or migration repair.

Before a destructive action, or to show impact in an application UI, call
`table.get_impact(action=...)` with `delete_rows`, `update_keys` or `drop_table`.
The API returns whether the caller may run it, every blocker, and a graph of
affected tables, foreign-key effects and reading updates; render that result
rather than re-deriving foreign-key or permission rules in the client. Cascading
foreign keys are allowed. Write on a table depends only on its own roles; the
cascade effects in the result are information, never a reason the action is blocked.

On a TimescaleDB DataSource, time-index tables are hypertables. Their compression
and retention policies are set only through `TimeIndexMetaTable.set_timescale_policies`
(`tables.update`, `editor`) and read with `get_timescale_policies`. Do not add policies to table
contracts or Alembic revisions; to keep them in code, call the client from a
bootstrap Job. Retention permanently drops older chunks, including backfills.

## Validation

Check every table and column you authored against
[Build a table](#build-a-table-every-attribute): the table name, a four-part description, two to
six labels, and `label` and `description` on every column. Check FK targets and time grain
against the actual workflow. After `metatables migrations upgrade`, find each new table with
`column_search` on one of its column names. Run relevant behavior tests and the example tests.
State whether validation used local contracts, a disposable database, or a
configured service. Never claim an end-to-end deployment result from an import
check. Preserve published contracts unless the task authorizes their evolution.

## Bounded transfers and recovery

Read [Bounded reads, uploads, and recovery](https://mainsequencecorp.github.io/MetaTables/client/bounded-transfers/) for transfer contract v1. Prefer
`MetaTable.iter_rows()` for structured relation batches and
`TimeIndexTableRef.iter_batches()` for typed time-index frames. Existing complete
DataFrame readers have row, serialized-byte, and elapsed-time budgets; increase
client collection budgets deliberately or narrow the selection. Offset pages do
not provide a snapshot, and iterators do not prefetch.

Uploads remain sequential, with at most 10,000 rows and byte checks per chunk.
Each chunk commits independently. Preserve an explicit operation UUID and input
for restart recovery. On an uncertain outcome, inspect `upload_receipt()` before
resubmitting; do not assign a fresh key to bypass uncertainty. Administrator
reconciliation requires verified physical evidence. This workflow uses the Main
Sequence API and has no Artifact or temporary-URL dependency.

Only an explicit capacity refusal (`transfer_capacity_exceeded` or
`database_connections_busy`) confirms that capacity blocked execution.
Respect `Retry-After` and the remaining budget. Never infer that a write is
safe to repeat from HTTP 503 alone or from `TransferOutcomeUnknown`.

To see where a slow or failed call went, read its `dependency.call.completed` or
`dependency.call.failed` line in the caller's logs, then search the API release's logs
for that line's `trace_id`: the request's `http.request.completed` line has the API's
database and phase timings under `data`. See
[Follow a call into the API](https://mainsequencecorp.github.io/MetaTables/operations/recovery-and-observability/#follow-a-call-into-the-api).

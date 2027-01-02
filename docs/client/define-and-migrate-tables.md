# Define and migrate managed tables

Each application owns its Alembic provider and revision history. The MetaTables
client runs that code in the application's Python environment using the selected
runtime's database connection. The API supplies authorization, catalog reservation,
and finalization. MetaTables system migrations remain separate admin operations.
See [ADR 0013](../adr/api/0013-application-owned-migrations.md).

Managed table authoring is migration-first. Define SQLAlchemy models, select a
provider, create and review an Alembic revision, apply it, and finalize the catalog
bindings. Do not call a managed model's `register()` in ordinary application code.

[The table example](../examples/tables.py) defines an `Account` and a daily
`Balance` table. `Account` uses `PlatformManagedMetaTable`; `Balance` uses
`PlatformTimeIndexMetaTable` with grain `["time_index", "account_uid"]`. Both
carry a description, a concept name, a namespace, and column descriptions. The balance's
foreign key uses the account's SQLAlchemy `__table__.fullname`, here `ledger.account`, so
its target matches the actual metadata key. Use `MetaData()` without a schema: the
namespace sets each table's schema.

In your own package, include every model needed by the migration stream. Table names
have no application prefix, because the namespace already says whose they are.

## Scaffold a provider

For an importable package `ledger` with models in `ledger.tables`:

```bash
metatables migrations scaffold \
  --package ledger \
  --module ledger.migrations \
  --namespace ledger \
  --base ledger.tables:Base \
  --metadata ledger.tables:Base.metadata
```

`--namespace` names the provider. The one value becomes its migration namespace, its
revisions folder `versions/ledger/` and the namespace of its Alembic version table,
`ledger.alembic_version`. It does not decide which namespace the tables are in: each model
declares its own. See [Put tables in a namespace](#put-tables-in-a-namespace).

The scaffold creates a provider, model registry, Alembic environment, revision
template, and versions directory under the chosen source root. The provider is a
`build_metatable_migration_provider` call, which accepts every option of
`AlembicMetaTableMigration`. Add `--branch-access ledger=editor` (repeat it per
namespace) to declare the roles of every workload deployed from the repository's
branch; see [Migrate in the deployment workflow](deploy-application-migrations.md#give-the-job-access). Edit its
`registry.py` to return the intended `Account` and `Balance` models. Scaffold
creation alone does not select all imported models or migrate a database.
Use `--source-root` and `--code-repository-root` if your layout differs from `src/`.

### Provider placement

Where the provider lives is the application's choice. Its module name, however,
must be unique in every environment that installs the package. A library's
provider ships in its wheel and runs next to providers from other libraries. If
two packages install the same top-level module, such as `migrations`, the later
install overwrites the earlier one's files and imports load the wrong provider.
Pass `--module` with a module the application owns, such as `ledger.migrations`
or `ledger_migrations`. Without it, the scaffold creates a top-level `migrations`
module. A hand-written `build_metatable_migration_provider` call must set
`script_location` and `version_location_prefix` to that module, because both
default to `migrations:`. Before releasing, list the built wheel with
`python -m zipfile -l <wheel>` and check that every top-level entry belongs to the
application.

Two providers in one namespace would share its `alembic_version`. Give the second one
another name with `--alembic-version-table-name`.

## Author and execute in the application

Use the same Python provider reference for authoring and execution:

```bash
metatables migrations revision --provider ledger.migrations:migration --message "create ledger"
metatables migrations upgrade --provider ledger.migrations:migration
metatables migrations current --provider ledger.migrations:migration
metatables migrations downgrade 0001 --provider ledger.migrations:migration
```

Revision defaults to autogeneration against the selected environment connection.
Use `--no-autogenerate` for offline authoring, or `--sqlalchemy-url` for an explicit
authoring database. Review generated DDL before applying it. Upgrade and downgrade
accept Alembic revision targets. Applied revision IDs are read from the database.

Autogenerate reads only the schemas of the provider's own tables and compares only the
tables in its `target_metadata`, matched by schema and name. It never proposes dropping a
table, so other owners' tables in the database are left alone. It refuses to run while the target holds no table: define or
import the models first, and when they use another declarative base, target that
base's metadata or `metadata_for_models(models)`. To remove a table, including the
provider's last one or the old copy of one that moved to another schema, write the
drop in a revision created with `--no-autogenerate`. A provider that sets
`include_name_hook` declares its own scope instead and gets neither protection, so
that hook must admit only the application's tables.

Once the provider has a revision, autogenerate through the environment connection
needs the applied baseline: the provider's version table at the script heads, and its
active tables visible on that connection. Tables that the new revision adds are not
part of that baseline. A refused baseline reserves no table; run
`metatables migrations upgrade` and author again. When the models are already ahead of
the history, that upgrade applies the existing revisions and then reports
`physical_table_missing` for the tables still to author; the next `revision` creates
them.

Leave the transaction to Alembic inside a revision. On every engine, what a revision
commits itself stays committed if the run later fails; on success the work and version
rows after that commit are committed too. A revision that rolls back the transaction,
with `op.get_bind().rollback()` or a session's `rollback()`, fails and is not recorded.
To recover from an error inside a revision, use a savepoint from
`op.get_bind().begin_nested()`.

### Autogenerate on SQLite

A revision autogenerated on SQLite is written for PostgreSQL, since 0.1.75:

- A colon before a word is escaped inside `sa.text()`, defaults, checks and computed
  columns, as in `'{"a"\:1}'`; unescaped, SQLAlchemy reads it as a parameter and writes
  `NULL`. Keep the backslash, and look for such colons in older revisions.
- An expression whose SQL differs carries both forms, chosen by
  `op.get_context().dialect.name` when the revision runs.
- SQLite records neither PostgreSQL types (`JSONB`, time zones, `UUID`) nor some
  options of indexes, defaults and constraints, so autogenerate reads them from the
  provider's revisions. It runs their `upgrade()` functions offline, as
  `alembic upgrade --sql` does, with no database to write to. A revision must
  therefore have no effect outside the database, such as an HTTP call.
- It never guesses. A revision that needs rows or inspection to run, raw DDL, and
  `Table.create()` of a current model make what came before unknown. Autogenerate then
  warns, names the revision, and starts the downgrade with a check that raises on
  other dialects than SQLite. Write that previous state and remove the check, or
  autogenerate the revision on PostgreSQL. A warning that types cannot be compared
  means a change such as `JSON` to `JSONB` was not detected: write it by hand.
- A constraint without a name gets the one PostgreSQL gives it, such as
  `posting_account_id_fkey` or `posting_code_key`. After a table or
  column rename PostgreSQL keeps the earlier name; autogenerate warns, so check it.
- Changes of SQL comments, and changes or removals of expression indexes, are not
  detected on SQLite. New expression indexes are.

Revisions generated before 0.1.75 keep what they say. Check those authored on SQLite
before applying or downgrading them on PostgreSQL.

### Name the schema in a revision

A revision names every table's schema, as autogenerate writes it, and it runs unchanged on
every engine:

```python
def upgrade():
    op.create_table(
        "posting",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("ledger.account.id"), nullable=False),
        schema="ledger",
    )
    op.create_index("ix__ledger__posting__account_id", "posting", ["account_id"], schema="ledger")
```

- An operation without `schema=` looks for the table outside every namespace.
- The namespace is in the index name because one SQLite file has one set of index names. An
  index named `ix_code` in two namespaces works when hosted and fails locally. MetaTables'
  own naming convention, `sqlalchemy_naming_convention()`, adds it.
- To read or change rows, describe the table with SQLAlchemy:
  `sa.table("posting", sa.column("code"), schema="ledger")`. Hand-written SQL in
  `op.execute("...")` is sent as it is, so `ledger.posting` in it runs on a hosted engine
  only; see [SQL you write by hand](#sql-you-write-by-hand).
- A migration creates no schema. The API creates it when the client registers the tables,
  before the first revision runs.
- When you give Alembic your own SQLite connection, create its engine with
  `create_engine("sqlite+metatables:///path/to/file.sqlite")`. A plain `sqlite://` connection
  does not know namespaces and is refused.

For local work, initialize the runtime explicitly and select its API connection:

```bash
metatables init --local
metatables --local runtime initialize
metatables --local migrations upgrade --provider ledger.migrations:migration
```

The local API must already be running; `--local` selects its connection, so inspect
runtime status to verify the database actually selected in Settings.

Applications and libraries use the same public import in their migration Job or
explicit setup function:

```python
from metatables import upgrade_application

result = upgrade_application("ledger.migrations:migration")
```

The shared runner automatically uses the installed client's table inventories and
the API's batched finalization. No separate batching import or option is needed.
Keep this call in the explicit migration lifecycle, rather than executing it when
a library is imported. See [migration timings](deploy-application-migrations.md#migration-timings)
for diagnostics and the client/API updates needed to receive these optimizations.

For current and downgrade, use `metatables.migrations.runner.run_migration` with
`operation="current"` or `operation="downgrade", revision="0001"`.

Hosted runtimes are migrated by the application's deployment workflow, not from a
developer machine: a Job applies the providers from the candidate image before
the application rolls out. See
[Migrate in the deployment workflow](deploy-application-migrations.md).

The provider is installed only in the application process. Remove the retired
`application_migration_providers` setting from existing deployment configuration;
replace old aliases with application Python references. No API provider registration,
application code installation, or redeployment is required.

The connection uses the selected DataSource's configured database login. Environment
operators supply its CREATE/ALTER/DROP and ownership privileges. MetaTables does not
provision migration roles or sandbox DDL. API `tables.migrate` checks continue to protect
catalog operations and connection admission; they do not limit direct database DDL.
Runtime connection credentials are private and must not be logged or persisted.

The client reserves bindings, executes Alembic, closes its database connection,
and finalizes physical contracts through the API. Finalization refreshes catalog
metadata and governed-SQL permissions, including cleanup of dropped provider tables.
A time-index table's cadence follows its model: `upgrade head` stores a changed
`__cadence__` and clears one the model no longer declares, with no revision. An empty
description, by contrast, keeps the stored one. Refreshing the cadence needs an API
of 0.1.74 or later; an earlier one refuses the finalization with 422.

## Put tables in a namespace

A namespace is a schema of the database, and a table is in exactly one
([ADR 0042](../adr/api/0042-a-namespace-is-a-database-schema.md)). A role on a namespace
applies to every table in it. Every model declares `__metatable_namespace__`, usually once on
the application's base class:

```python
from sqlalchemy import ForeignKey, Integer, MetaData
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class LedgerTable(PlatformManagedMetaTable):
    __abstract__ = True
    __metatable_namespace__ = "ledger"


class Account(LedgerTable, Base):  # ledger.account
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class Posting(LedgerTable, Base):  # ledger.posting
    __tablename__ = "posting"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("ledger.account.id"))


class Statement(LedgerTable, Base):  # ledger_reporting.statement
    __tablename__ = "statement"
    __metatable_namespace__ = "ledger_reporting"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
```

The same models work on every engine. Only the place of the table differs:

| Engine | `Account` above is stored as |
| --- | --- |
| PostgreSQL, TimescaleDB, SQL Server | table `account` in schema `ledger` |
| MySQL | table `account` in database `ledger` |
| SQLite | table `ledger__account` in the one local file |

- **Name:** lowercase letters, digits and underscores, at most 63 characters, not starting with
  a digit. A declared name is cleaned, so `erp-base` becomes `erp_base`. Names that an engine
  or MetaTables uses itself, such as `public`, `pg_data`, `metatables` or `auto_ontology`, are refused
  on every engine.
- **Foreign keys** name the schema: `ForeignKey("ledger.account.id")`, or
  `f"{Account.__table__.fullname}.id"`. They may point into another namespace, on every engine.
- **Do not set `schema`** in `__table_args__` or `MetaData`. The namespace sets it, and another
  value is refused.
- **The first registration creates a missing namespace** and its schema. The identity that runs
  the migration gets `editor` on it. On an existing one it needs `tables.create`. A schema that
  exists already and that MetaTables did not create is refused, because another application may
  own it.
- **To share only some tables**, put them in a namespace of their own, like `Statement` above,
  and grant a Team a role there. It also covers the tables added later. Or grant a role on each
  table.
- **Moving a table to another namespace is a migration.** Write one revision that creates the
  table in the new namespace and copies the rows, and a later one that drops the old table. To
  the catalog the new one is another table, with its own `uid`. Changing only the model, or
  `ALTER TABLE ... SET SCHEMA`, is refused before any DDL.
- **Every model needs `__metatable_namespace__`.** One without it is refused. A model that brings
  its own `__table__` also names the schema there: `Table("statement", ..., schema="ledger")`.

### SQL you write by hand

SQLAlchemy writes the right name on every engine. SQL that you write yourself is never
changed, so take the table's name from the model:

```python
from metatables import MetaTable


def account_names():
    accounts = MetaTable.get(namespace="ledger", physical_table_name="account")
    return accounts.run_query(f"SELECT name FROM {Account.sql_name()} ORDER BY name")
```

`Account.sql_name()` is `ledger.account` on a hosted engine and `ledger__account` on SQLite. It
asks the API which engine it uses; `sql_name(dialect="postgresql")` names one instead. SQL that
contains one of the two names itself runs only on that kind of engine. Always name the
namespace: a short name such as `account` is not looked up in it.

## Name what a table is about

A table has two names, both written by hand. `__tablename__` says where the data is: the
concept, such as `sales_order`, in the application's namespace. `__metatable_concept_name__`
says what the data is about, in the words people use for it
([ADR 0041](../adr/api/0041-a-project-declares-its-concepts-in-code.md)):

```python
from sqlalchemy import Integer, MetaData
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class SalesOrder(PlatformManagedMetaTable, Base):
    __tablename__ = "sales_order"
    __metatable_description__ = "One row per customer order, from quotation to delivery."
    __metatable_concept_name__ = "Sales Order"
    __metatable_namespace__ = "erp"
    __metatable_example_queries__ = [
        {
            "name": "How many customer orders are there?",
            "description": "All orders, including quotations.",
            "sql": "SELECT count(*) FROM erp.sales_order",
        }
    ]

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
```

Both attributes are optional, and a change to them needs no revision: `upgrade head` saves
it. Where the API runs Auto Ontology, every deployment then sends the concept there in the
background, with what the table already declares: its description, column labels, foreign
keys, labels and namespace. In a deployment without Auto Ontology they have no further effect.

- Tables of one provider with the same concept name become one concept. Two providers cannot
  use the same name: Auto Ontology refuses the second, and the API logs it.
- **Give every table a concept name**, also one that mostly serves the application, such as a job
  log or an audit table, and one that only connects two others. MetaTables never makes a name up:
  without one it sends no concept, and nothing warns about it. Auto Ontology's agent is then
  usually not told how to join the table, and finds it less easily.
- The one exception is a library class that each project turns into its own table. Write the name
  on the project's own class instead.
- A foreign key between two tables with a concept name becomes the relationship between the
  concepts: `customer_id` with `ForeignKey("erp.customer.id")` gives "Sales Order" → "Customer".
  Nothing else declares it, and a key column without `ForeignKey` sends none. Say what the
  relationship means in the column's description, such as "Customer who placed the order".
- Auto Ontology's own AI step is off by default. When it is on, it drafts a concept for a table
  without one, with a name the AI chose.
- Write the full SQL of an example query, with the namespace and the table name of the hosted
  engine. Nothing is filled in.
- The code is the source. An edit made by hand in Auto Ontology is overwritten by the next
  deployment; concepts, tags and examples people add there themselves stay.
- An API from before this feature does not store the two attributes. The upgrade says so and
  continues.

`__metatable_identifier__` is no longer required. A table without one gets its table name as
identifier, and an existing table keeps the identifier it has. Find tables by
`namespace` and `physical_table_name`. The client skill `metatables-concept-names` moves a library from
identifiers to these two names.

## Protect a column with application encryption

A password, API key or token stored in a table should be readable by the
application that stores it and by nothing else. Declare the column with
`EncryptedString` and name the Environment Secret that holds the application's
key ([ADR 0025](../adr/client/0025-application-encrypted-columns.md)):

```python
from sqlalchemy import Integer, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import EncryptedString, PlatformManagedMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Credential(PlatformManagedMetaTable, Base):
    __tablename__ = "credential"
    __metatable_namespace__ = "ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    api_key: Mapped[str | None] = mapped_column(
        EncryptedString(secret="LEDGER_DATA_KEY"),
        info={"label": "API key", "description": "Key the collector presents to the broker."},
    )
```

The client encrypts a value before it leaves the application and decrypts it after
it arrives, with the key read from the Secret in that same process. The API, the
Admin, the Analyst, raw SQL and the database only ever see an opaque envelope, so
sharing the table shares nothing protected, and an Organization admin reads the
envelope like anyone else. Reading a value needs both the table grant and
`value_reader` on the Secret.

- The column is `TEXT` in the database; `revision --autogenerate` renders it as
  `sa.Text()`. Migrations never need the Secret.
- Create the Secret once with `metatables encryption new-keyring`, in Command Center
  or with `mainsequence secrets create LEDGER_DATA_KEY`, and grant it to every
  workload that writes or reads the column in its workflow file:

  ```yaml
  access:
    secrets:
      - name: LEDGER_DATA_KEY
        policy: value_reader
  ```

- Compiled statements through the model's column, frame uploads and updater writes
  encrypt; `read_rows`, time-index reads and updater inputs decrypt. A process that
  cannot read the Secret still gets the row, with the column left sealed and named
  in `undecrypted_columns` (or `frame.attrs["undecrypted_columns"]`). Raw
  `run_query` results stay sealed; `decrypt_values(values, secret=..., table=...,
  column=...)` opens one column by hand. A write without the Secret fails; nothing
  is ever written in plaintext, and the API refuses plaintext uploads to the column.
- Equality on the column is meaningless, so it cannot be a key, unique, a foreign
  key, indexed, the time index or a grain column.
- Rotate with `metatables encryption rotate LEDGER_DATA_KEY`, store the printed
  keyring as the Secret's new value, run `metatables encryption re-encrypt --table
  <uid>` for each table, then drop the old key from the ring.

## Retire a table

A plain `delete()` of an Alembic-managed table answers 409. Retire it in one of two
ways. Both delete the table's rows.

**Through its provider**, the normal way, which every Environment replays:

1. Remove the model from the registry and the target metadata.
2. Create a revision with `--no-autogenerate`. Write `op.drop_table(...)` in
   `upgrade()` and the table's creation in `downgrade()`. Drop or alter the tables
   that reference it first.
3. Run `metatables migrations upgrade`. Finalization removes the catalog row.

```bash
metatables migrations revision --provider ledger.migrations:migration --message "retire posting" --no-autogenerate
metatables migrations upgrade --provider ledger.migrations:migration
```

**By a confirmed override**, for a teardown outside the provider's history, such as a
provider whose code is gone:

```python
def tear_down(table):
    impact = table.get_impact(action="drop_table", override_schema_management_protection=True)
    if impact.allowed:  # review impact.nodes before confirming
        table.delete_with_cascade(
            confirm_cascade_delete=True, override_schema_management_protection=True
        )
```

The override also deletes every table that references this one; on a provider's
Alembic version table, it deletes all of that provider's tables. It changes only the
runtime it runs on and writes no revision. If the provider still declares the model,
its next upgrade fails with `physical_table_missing` until the model is removed, and
its revisions create the table again on a new database.

## Rename a table

A table keeps its MetaTable, with its uid, roles, labels, updates, runs and
the foreign keys that point at it, when a revision renames it
([ADR 0037](../adr/api/0037-a-renamed-table-keeps-its-metatable.md)):

1. Change the model's `__tablename__`, and every `ForeignKey` that names the table.
2. Create a revision with `--no-autogenerate`. Write
   `op.rename_table("old", "new", schema="ledger")` in `upgrade()` and the reverse in
   `downgrade()`. Autogenerate never
   writes a rename. It would write a new, empty table, so against a database it stops: with
   `... looks renamed`, or with `Identifier ... is already in use` when the model has one.
3. Run `metatables migrations upgrade`. Finalization binds the MetaTable to the new
   name once the new table exists and the old one does not.

```python
def upgrade():
    op.rename_table("posting", "entry", schema="ledger")


def downgrade():
    op.rename_table("entry", "posting", schema="ledger")
```

`ALTER TABLE ledger.old RENAME TO new` in `op.execute` is followed too. A rename the migration
cannot follow, such as SQL sent through `op.get_bind()`, stops the upgrade before any
DDL when it could be a rename, and names the tables. So does a rename whose new name no
model declares, and a rename to a name another MetaTable already has.

An upgrade also stops when a new table has more than half of the columns of a table that no
model declares any more, and no revision says what became of that one. If the new table
really is another one, drop the old table in one revision and create the new one in a later
revision, or keep both by giving the new model an `__metatable_identifier__`.

A new table with the old name goes in a later release than the rename. The deployed release still reads the old name until the new one replaces it.

## Rename a column

A renamed column keeps what the catalog holds about it: a description, label or logical
name set through the API or the Admin, and, for a time-index table, its place in the
time-index profile
([ADR 0039](../adr/api/0039-a-renamed-column-keeps-what-the-catalog-holds-about-it.md)).
A time-index table's time and index columns change only this way:

1. Rename the model's column. For a time or index column, change `__time_index_name__`
   or `__index_names__` to match.
2. Create a revision with `--no-autogenerate` and write the rename both ways.
   Autogenerate writes a drop and an add, which lose the column's rows.
3. Run `metatables migrations upgrade`. The result's `renamed_columns` lists the
   renames finalization applied.

```python
def upgrade():
    op.alter_column("prices", "key", new_column_name="symbol", schema="market")


def downgrade():
    op.alter_column("prices", "symbol", new_column_name="key", schema="market")
```

`ALTER TABLE market.prices RENAME COLUMN key TO symbol` in `op.execute`, and `alter_column`
inside `batch_alter_table`, are followed too. When the time and index columns a model
declares are not the table's after the revisions' renames, the upgrade stops before any
DDL and names both: an autogenerated drop and add, a model changed without a revision,
or a different grain, which is a new table. A rename the migration cannot see, such as
SQL sent through `op.get_bind()`, fails finalization with `time_index_column_missing`
once the DDL has run; a revision that renames the column back repairs it.

### A key changed before 0.1.94

Upgrades before MetaTables 0.1.94 accepted a revision that gave a time-index table another
key, and left the profile naming the old columns. From 0.1.94 on, every upgrade of such a
provider is refused, with `declares the time-index columns` or `time_index_column_missing`.

Upgrade the MetaTables API to 0.1.97 or later, then the application's `mainsequence-metatable`,
and run `metatables migrations upgrade` again. It needs no new revision. The upgrade corrects
the profile when the table has a unique key over the columns the model declares and none over
the stored ones, and rebuilds the table's index statistics from its rows. The result's
`corrected_time_indexes` lists each corrected table with its old and new columns. The table
keeps its uid, roles, updates and rows. `time_index_key_missing` means the table has no such
key.

## Evolve and recover

Add a new revision for every later schema change. Never rewrite revisions that
may already have been applied. Review autogenerated column drops and foreign keys.
Revisions generated before client 0.1.73 can hold a `drop_table` for a table of
another owner: check those not yet applied everywhere before applying them.
A failed finalization can leave physical DDL committed with catalog rows still
reserved; inspect the per-table result and actual schema before retrying.
`downgrade` is a physical schema operation and must be reviewed as carefully as
upgrade. A destructive catalog cascade is not migration reconciliation.

See [catalog migrations](../operations/catalog-migrations.md) for the different
migration stream that belongs to the API itself.

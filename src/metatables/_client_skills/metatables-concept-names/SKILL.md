---
name: metatables-concept-names
description: "Move a library or application from `__metatable_identifier__` to two names written by hand: the table name, which is the concept in the application's namespace, and the concept name people use for what the table holds. Covers fixing today's table names without renaming a table, naming new tables, asking the user whether to rename old ones, finding tables by table name instead of identifier, choosing concept names, and when the identifier can go. Use it first for libraries that build table names from the identifier. The migrations skill covers how to author the revisions."
---

# Table names and concept names

## What changes

A table has two names, both written by hand:

- **The table name** says where the data is: the concept, such as `sales_order`, in the
  application's namespace, which is a schema of the database: `erp.sales_order`.
- **The concept name** says what the data is about, in the words people use. It goes directly
  below the description and replaces the identifier. Every table gets one, and someone has to
  write it: a table without a concept name gets no concept.

Before:

```python
__tablename__ = "bars_1d_adjusted"
__metatable_namespace__ = "acme_connectors"
__metatable_identifier__ = "acme_stock_bars_1d_adjusted"
__metatable_description__ = "One row per asset per US trading day. Daily stock prices ..."
```

After:

```python
__tablename__ = "bars_1d_adjusted"
__metatable_namespace__ = "acme_connectors"
__metatable_description__ = "One row per asset per US trading day. Daily stock prices ..."
__metatable_concept_name__ = "Acme Daily Stock Price"
```

## Check the installed client

An older client does not have concept names. Ask the one this project installs:

```bash
python -c "from metatables import PlatformManagedMetaTable as T; print(hasattr(T, '__metatable_concept_name__'))"
```

- **`False`:** do steps 1 to 5 and stop. Keep every `__metatable_identifier__`: migrations
  refuse a model without one. A concept name written now raises no error and does nothing, so
  do not add it, and do not tell the user that a concept was created.
- **`True`:** do all the steps. The API must have them too. An older one does not store them:
  the upgrade then prints `This MetaTables API does not store concept names and example queries
  yet`. Tell the user that the API must be upgraded.

Steps 1 and 2 change no table and need no migration. Release them on their own, before
anything else.

## 1. Save today's table names

Do this before any edit. Save the script as `table_names.py`:

```python
import json
import sys
from importlib import import_module

module, _, attribute = sys.argv[1].partition(":")
provider = getattr(import_module(module), attribute or "migration")
names = {f"{m.__module__}.{m.__qualname__}": m.__table__.fullname for m in provider.metatable_models}
print(json.dumps(names, indent=2, sort_keys=True))
```

Run it with each migration provider of the repository, for example:

```bash
python table_names.py acme_portfolio.migrations:migration > names_before.json
```

## 2. Write each table name by hand

Write exactly the name in `names_before.json`, without the namespace before the dot, even if you
would choose another one today: step 4 is where a name can change. For example, in a library
`acme-portfolio` that builds the name from the identifier, `Asset` gives `acme_portfolio.asset`:

```python
class AssetTable(PortfolioMetaTableMixin, PortfolioBase):
    __tablename__ = "asset"  # written by hand from now on
    __metatable_identifier__ = "Asset"
```

- A model that already has its own `__tablename__` needs no change.
- Leave alone the tables a library creates for each project that uses it, such as the
  `<Contract>Instance` classes of a library with one table per contract. Their names are
  generated, and the library can refuse a `__tablename__` on them.

**Why this comes first:** while the name is built from the identifier, changing that text
changes the table's name. The generated migration then creates a new, empty table and points
the foreign keys at it, while the rows stay in the old one.

Check both:

1. Run the script again. Its output must be the same as `names_before.json`.
2. Generate a revision against a local database where every migration is applied. `upgrade()`
   must contain only `pass`. Delete that revision. If it contains anything else, a name
   changed: correct the name and do not apply the revision.

Use the [local development skill](../metatables-local-development/SKILL.md) for the local
database and the [migrations skill](../metatables-migrations/SKILL.md) for the commands.

## 3. Name new tables after their concept

Use `sales_order` and `purchasing_order` in namespace `erp`. The namespace is the application, so
the name does not repeat it, and the module belongs to the concept.

Follow the "Table name" rules of the
[table skill](../metatables-meta-tables/SKILL.md#table-name), which has every attribute of a
table. What matters most here: write the name by hand, and never build it from the identifier
or the concept name.

## 4. Ask the user whether to rename old tables

**This is the user's decision.** Do not rename a table without asking, and do not decide to
keep the old names without asking either.

1. List the tables in `names_before.json` whose names do not follow step 3, each with the name
   you propose. Leave out tables you do not own and names a library generates. If none is left,
   go to step 5.
2. Find who uses each name: the models, foreign keys and SQL of this repository, and other
   projects.
3. Ask the user whether to rename all of them, some or none. Give them the list and these
   facts:
   - A renamed table keeps its uid, access, description, labels and history, and is still
     found by its identifier.
   - The running version of the application fails on the renamed tables from the migration
     until the new version is up.
   - Other projects that write the name in their SQL or foreign keys must change at the same
     time. Name them.
   - MetaTables' own rename tests run only on SQLite. On another engine, such as PostgreSQL,
     the rename must first be tried on a test database.
   - Now is the best time. After step 5 the code finds tables by these names, and a later
     rename has to change those lookups too.
4. Wait for the answer. Without one, rename nothing and do not start step 5.

For example:

> These 2 tables are not named after their concept:
>
> - `erp.erp_sales` → `erp.sales_order`
> - `erp.po` → `erp.purchasing_order`
>
> Only this project uses them. A rename keeps their data, access and history, but the running
> application fails on them until its new version is up. Should I rename both, only one, or
> keep the names?

**For the tables the user wants renamed**, before step 5:

1. Follow "Rename a table" in the
   [migrations skill](../metatables-migrations/SKILL.md#rename-a-table): change
   `__tablename__`, the foreign keys and the SQL, and write `op.rename_table` by hand. A
   generated revision never renames: it is refused, or it creates a new, empty table.
2. Apply it to the local database, then generate another revision. It gives the indexes their
   new names, because they still have the old table's. Release both revisions together.
3. Run the script from step 1 again. The only differences from `names_before.json` must be the
   renames the user approved.

**For the tables the user wants to keep**, change nothing. Step 5 uses the names they have.

## 5. Find tables by table name

Look for every use of the identifier, in the code, its tests and its documentation:

```bash
grep -rnE "metatable_identifier|from_identifier|identifier(__in)?=|\.identifier\b" src tests docs
```

Many matches are about other identifiers, such as an asset's. Change only those of a
MetaTable:

```python
# before
MetaTable.get(identifier="acme_stock_bars_1d_adjusted")
TimeIndexTableRef.from_identifier("acme_stock_bars_1d_adjusted")

# after
MetaTable.get(namespace="acme_connectors", physical_table_name="bars_1d_adjusted")
TimeIndexTableRef.from_physical_identity(
    schema="acme_connectors", table_name="bars_1d_adjusted"
)
```

- For several tables at once, use `MetaTable.filter(namespace=..., physical_table_name__in=[...])`.
- Where you have the model, use `Model.__table__.schema` and `Model.__table__.name` instead of
  repeating the text.
- Always give the namespace: a table name is unique only within one namespace of one DataSource.
  With several DataSources, also filter by `data_source__uid`.
- These lookups work on every engine. On local SQLite the table found shows `ledger__account` as
  its `physical_table_name`, because SQLite has no schemas: do not compare that field yourself.
- Code that reads a fact out of the identifier must take it from where it is declared. For
  example, where code reads the cadence from `PriceHistory.1d`, use the table's `cadence`.

## 6. Write the concept names

Only when the check above prints `True`.

**Every table gets one.** That includes tables that mostly serve the application, such as a job
log, sync runs, audit events or settings, and tables that only connect two others. Without a name,
MetaTables sends no concept. Agents that use Auto Ontology are then usually not told how to join
the table, and find it less easily. The
[table skill](../metatables-meta-tables/SKILL.md#concept-name) says more.

Nothing warns about a missing name, so go through every model of each provider. An earlier version
of this skill left out technical tables: give those a name too.

**Then show the user the whole list** with the name you propose for each table, and let them
decide. The code does not contain the names people use. For example:

> These are the concept names I propose:
>
> - `erp.sales_order` → `Sales Order`
> - `erp.purchasing_order` → `Purchase Order`
> - `erp.sales_audit_event` → `Sales Order Change`
> - `erp.job_log` → `Job Run`
>
> Are these the names people use?

**Names must be written for people.** To find one:

1. Read the table's description. "One supplier purchase order ..." already says what a row is.
2. Write what a person would call one of them: singular, with spaces and capitals, such as
   `Purchase Order`. Not `erp_purchasing.order`, `PurchaseOrder` or `Purchase Orders Table`.
3. Look for the same word in the project's other tables and in other projects. If it means
   something else there, add the word that tells them apart.

Rules:

- **A concept is not a table.** Tables of one project that hold the same thing get the same
  concept name.
- **Different things need different names, also inside one project.** Tables of a project with
  the same concept name become one concept, even when they are about different things.
- **Two projects cannot use the same name.** Say whose it is when others have the same thing:
  `Acme Order` and `Globex Order`.
- **The one exception is a library class that each project turns into its own table.** Every project
  would inherit the same name, and only the first would be accepted. Write the name on the
  project's own class instead.
- The description stays in `__metatable_description__`. There is no separate one for the
  concept.

### Check the relationships

A foreign key between two tables with a concept name becomes the relationship between the
concepts: `erp.sales_order.customer_id` → `erp.customer.id` gives `Sales Order` → `Customer`.
Nothing else declares it, so check each table:

1. **Does each foreign key column say what the relationship means?** Its description should read
   "Customer who placed the order", not "Customer id". Correct it: a description needs no
   revision.
2. **Does a column hold another table's key without a `ForeignKey`?** Then no relationship is sent,
   and nothing warns about it. List these columns for the user and ask which to declare. Do not
   add one without asking: it changes the database, needs a revision, and fails where existing
   rows point to nothing.
3. **Does the table on the other side have a concept name?** Without one the concepts are not
   linked. If that table is this project's, propose a name for it. If it is another project's, tell
   the user which project has to add one.

The [table skill](../metatables-meta-tables/SKILL.md#relationships-between-concepts) has an
example and the cases that give no relationship.

### Examples

These show how to name new tables and their concepts. Some of the tables have another name
today, such as `erp.erp_sales`. Their concept name is the same whether or not the user
renames them.

**Sales orders and purchase orders.** `erp.sales_order` and `erp.purchasing_order` cannot both
be `Order`. They are in one project, so they would become one concept that mixes what customers
buy with what the company buys.

```python
__tablename__ = "sales_order"
__metatable_description__ = "One customer quotation or confirmed sales order ..."
__metatable_concept_name__ = "Sales Order"
```

```python
__tablename__ = "purchasing_order"
__metatable_description__ = "One supplier purchase order or confirmed purchasing order ..."
__metatable_concept_name__ = "Purchase Order"
```

**Tasks.** `erp.project_task` is "one delivery work item within a project", and
`crm.task` is "one follow-up belonging to a contact". They cannot both be `Task`:
use `Project Task` and `Contact Follow-up`.

**Accounts.** `Account` alone says nothing, because three tables hold different ones:

- `erp.ledger_account`, an account in a company's chart of accounts: `Ledger Account`
- `erp.bank_account`: `Bank Account`
- `acme_connectors.account_details`: `Acme Brokerage Account`

**Daily prices, one thing in two tables.** `acme_connectors.bars_1d_adjusted` and
`acme_connectors.bars_1d_raw` both hold Acme's daily stock prices. Both get
`Acme Daily Stock Price`, not `Bars 1d Adjusted` and `Bars 1d Raw`.

**Logs, sync runs and audit events.** Name what one row is, not what it is about.
`erp.sales_audit_event` records who changed an order: `Sales Order Change`, because `Sales Order`
would mix the changes with the orders. `acme_connectors.account_sync_operation` records each run
of a sync: `Acme Account Sync`.

**A table that only connects two others.** `erp.sales_order_product` says which products are in
an order: `Ordered Product`. Its two foreign keys then link it to `Sales Order` and `Product`.

The next deployment saves the names, without a revision. If Auto Ontology runs beside the API,
it gets the concepts in the background. Edits made there by hand to a concept named in code are
overwritten by the next deployment: change the code instead. To add example queries, see
"Example queries" in the [table skill](../metatables-meta-tables/SKILL.md#example-queries).

## 7. Remove the identifier

Remove `__metatable_identifier__` from a model only when all of these are true:

- The check above prints `True`. Migrations then accept a model without an identifier.
- Nothing in the repository finds the table by it (step 5).
- No other project does. Ask the user who else reads the table.

Removing it changes no table and needs no revision. Existing tables keep the identifier they
have in the catalog, and a new table gets its namespace and table name as
identifier, such as `erp__sales_order`.

Until then, leave it exactly as it is. Changing it in the code does nothing to a table that
exists: migrations ignore the new value without a warning, and lookups with the new text find
nothing. Never put the concept name in it.

## Finish

Tell the user:

- which tables now have a name written by hand, and that the check in step 2 found no change;
- which old tables were renamed and which keep their names, as they decided in step 4;
- which lookups moved to the table name, and which still use the identifier;
- which concept name each table has, and which tables still have none and why;
- which concepts are now related through foreign keys, and which columns still hold another
  table's key without one;
- what is left because the installed client does not support it yet.

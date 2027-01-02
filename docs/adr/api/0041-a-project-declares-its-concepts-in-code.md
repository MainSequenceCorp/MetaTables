# ADR 0041: A project declares its concepts in code

> Amendment (2027-01-01): with [ADR 0042](0042-a-namespace-is-a-database-schema.md), the application is the table's namespace and no longer part of
> its name. Where this record recommends `application__concept`, read the concept in the
> application's namespace: `erp.sales_order`. `schema_table_name` is removed.

Status: Accepted (2027-01-01).

Implementation status: implemented on development, except concept owners. See
[Implementation](#implementation). Tested on 2027-01-01 against a local Auto Ontology at commit
`5f426c3a`, first the design with a throwaway script, then the finished code on PostgreSQL. The
results are under [Live test](#live-test).

Owner: MetaTables. The Python client has two new optional attributes and no longer requires the
identifier, the catalog stores the new attributes with the table, and the API's connector
sends the concepts.

Amends [ADR 0038](0038-auto-ontology-deployed-with-the-api.md). Related:
[ADR 0013](0013-application-owned-migrations.md) (application-owned migrations),
[ADR 0024](0024-namespace-and-table-access-roles.md) (roles),
[ADR 0028](0028-tables-in-several-namespaces.md) (namespaces declared in code) and
[ADR 0037](0037-a-renamed-table-keeps-its-metatable.md) (renamed tables).

## Context

In Auto Ontology a concept is something the business talks about, under the name people use
for it, such as *Purchase Order*. Its code calls it a term. **A concept is not a table.** The
table is where the data is stored, and one concept can have several tables.

Auto Ontology is made for databases that already exist and that nobody documented. It reads
the tables, and an optional AI step, *semantic compilation*, drafts the concepts. People then
correct the drafts by hand in its UI, again in every Environment.

MetaTables is in a different position. The project that creates a table also describes it, in
code. Most of what a concept needs is already written there. Two things are not:

- **The concept's name.**
- **Example queries.**

There is already a second name, `__metatable_identifier__`, but it mostly repeats the table's.
Of 192 tables in seven of our projects, 148 have an identifier with the same words as the
table name, 30 differ only by the project's name or a `TS` ending, and 14 really differ.
Nobody asks for `alpaca_stock_bars_1d_sip_all`.

## Decision

**A table can declare the name of its concept in code. When the project is deployed and Auto
Ontology is installed, MetaTables creates or updates that concept from what the table already
declares. Nobody enters it by hand.**

**The concept name takes the place of `__metatable_identifier__`. A table then has two names,
both written by hand: its table name, which says where the data is, and its concept name,
which says what the data is about.**

Two attributes are new, and both are optional:

| New attribute | What it holds |
| --- | --- |
| `__metatable_concept_name__` | The concept's business name |
| `__metatable_example_queries__` | A list of example queries, each with `name`, `description` and `sql` |

![What a table has in MetaTables and what it becomes in Auto Ontology, using Alpaca's daily prices. The table description becomes the concept's description, and the new concept name its name. Column labels become attributes, foreign keys links, table labels tags, the namespace a zone and owner access the owner. The new example queries are sent as written. Tables with the same concept name form one concept. Only the concept name and the example queries are new, and both are optional.](0041-concept-flow.svg)

### 1. What a project writes

Alpaca's daily prices, shortened, once the identifier is gone. Everything not marked `NEW` is
in the code today.

```python
class AlpacaStockBars1dSipAllStorage(AlpacaMarketsTimeIndexMetaTableMixin, ProjectBase):
    __tablename__ = "alpaca_connectors__bars_1d_sip_all"
    __metatable_description__ = (
        "One row per asset per US trading day. Daily stock prices (OHLCV bars) of US stocks "
        "and exchange-traded funds, adjusted for splits, dividends and other corporate actions, ..."
    )
    __metatable_concept_name__ = "Alpaca Daily Stock Price"  # NEW, replaces the identifier
    __metatable_labels__ = ["equities", "us", "prices", "alpaca"]
    __metatable_example_queries__ = [  # NEW
        {
            "name": "What was each stock's last closing price?",
            "description": "The latest daily close per stock, adjusted for splits and dividends.",
            "sql": (
                "SELECT DISTINCT ON (asset_identifier) asset_identifier, time_index, close "
                "FROM alpaca_connectors__bars_1d_sip_all "
                "ORDER BY asset_identifier, time_index DESC"
            ),
        }
    ]


class AlpacaStockBars1dIexRawStorage(AlpacaMarketsTimeIndexMetaTableMixin, ProjectBase):
    __tablename__ = "alpaca_connectors__bars_1d_iex_raw"
    __metatable_description__ = (
        "One row per asset per US trading day. Daily stock prices (OHLCV bars) of US stocks "
        "and exchange-traded funds, not adjusted for corporate actions, ..."
    )
    __metatable_concept_name__ = "Alpaca Daily Stock Price"  # NEW, same name: same concept
    __metatable_labels__ = ["equities", "us", "prices", "alpaca"]
```

The deployment creates this in Auto Ontology:

```text
Concept:        Alpaca Daily Stock Price
Description:    the two tables' descriptions, one after the other
Tables:         alpaca_connectors__bars_1d_iex_raw, alpaca_connectors__bars_1d_sip_all
Attributes:     18, which is 9 per table: Bar close time, Bar open time, Open, High, Low,
                Close, Volume, Trade count and VWAP, each with its column's description
Link:           to the concept of the Markets Asset table, from asset_identifier
Tags:           equities, us, prices, alpaca
Example query:  What was each stock's last closing price?
```

### 2. What becomes what

| In MetaTables | State | In Auto Ontology |
| --- | --- | --- |
| `__metatable_description__` | Exists | Concept description |
| `__metatable_concept_name__` | **New** | Concept name |
| A column's label and description | Exists | Attribute name and description |
| Foreign keys | Exists | Links between concepts |
| `__metatable_labels__` | Exists | Tags on the concept |
| `__metatable_namespace__` | Exists | Zone that holds the tables |
| Owner access, which is granted in MetaTables and not written in code | Exists | Concept owner |
| `__metatable_example_queries__` | **New** | Example queries |

- **Attributes.** A column without a label uses its column name. Foreign key columns become
  links, not attributes, as in Auto Ontology's own AI step.
- **Links** need a concept on both sides. The link above exists only once the Markets library
  gives its `Asset` table a concept name and that concept has been sent.
- **Zones** fit loosely. A namespace groups tables; a zone also decides who sees them in Auto
  Ontology's UI. Who belongs to a zone stays with Auto Ontology's administrators.
- **Owners** are set when the concept's tables have one owner and Auto Ontology knows that
  person or group. Otherwise the concept has no owner. **This is not built**: see
  [Implementation](#implementation).

`__metatable_identifier__` is not sent.

### 3. The table name

- **It is written by hand** and does not change when other text does. A library that builds it
  from the identifier, as the Markets library does (`Asset` gives `ms_markets__asset`), writes
  today's names down first. Otherwise a better concept name would also give the table a new
  name, and the generated migration would create a new, empty table.
- **`application__concept` is the recommended form wherever it is possible**, such as
  `alpaca_connectors__bars_1d_sip_all`. `schema_table_name(app, concept)` builds it, and a
  literal is as good. It is a recommendation: nothing is refused for having another name.
- **The user decides whether to rename existing tables** to this form. A rename keeps the
  table's uid, access, description and history (ADR 0037). Tables MetaTables does not own keep
  their names, and so do the tables a library creates for each project that uses it, whose
  names it generates.

### 4. The concept name

- **The user writes it.** MetaTables never builds a name from the identifier, the table name
  or `__project_storage_concept__`.
- **Same name in one project: one concept.** It has all the tables with that name. Its
  description is their descriptions, one after the other in the order of their table names,
  and its tags are all their labels.
- **Every table gets one**, also a table that mostly serves the application, such as
  `AccountSyncOperation`, and one that only connects two others. See
  [Why every table](#why-every-table).
- **The one exception is a library class that each project turns into its own table.** Every
  project would inherit the same name. The project writes it on its own class instead.
- **No name: MetaTables sends no concept for that table**, and nothing warns about it. Its
  description is still sent, as in ADR 0038. If Auto Ontology's AI step is on, it drafts a
  concept for the table, with a name the AI chose.
- **Two projects cannot use the same name.** Each project has its own concepts, and Auto
  Ontology refuses a second concept with a name it already has. The refusal is logged with the
  name and the tables, and does not fail the deployment.

#### Why every table

The first version of this decision left technical tables out, to keep them out of searches. That
was changed on 2027-01-01. Nobody had measured the clutter, and leaving a table out costs more
than it seemed. From Auto Ontology's source at commit `5f426c3a`:

- **Joins.** Its question agent is told how two tables join through the link from a column to the
  other concept's attribute. A table without a concept has no such link, in either direction. The
  agent is not shown a declared foreign key of one column, only keys of several columns.
- **Finding the table.** A search by meaning returns up to 8 concepts and 15 attributes, but only
  3 tables and 5 columns that have none. Its exact name still finds the table.
- **Auto Ontology expects it.** Its AI step makes a concept for every table, except those that only
  connect others. For these it writes the join itself, which does not happen while the step is off,
  as it is by default.

People also ask about these tables. "Who changed this order?" is answered by an audit table.

Checked on 2027-01-01 with the connector and the tests' stand-in for Auto Ontology, on five tables:
customers, orders, products, an audit table of orders, and a table that connects orders and
products. Without names on the last two, one link between concepts was sent. With names, all four
were, and a second deployment changed nothing. The connecting table's concept has links and no
attributes. **Not tested on a live Auto Ontology:** such a concept, and how much the extra concepts
get in the way of a search.

### 5. The identifier goes away in steps

It cannot simply become the concept name. An identifier is unique, and two tables can have the
same concept. Applications also find tables by it, so it can never change, while a concept
name can improve.

1. **Libraries write their table names by hand.** This needs nothing new. If the user wants old
   tables renamed, it happens here, while code still finds them by identifier.
2. **Code finds tables by table name** instead of identifier, with the filter
   `physical_table_name` or `TimeIndexTableRef.from_physical_identity`. Both exist, and
   Interactive Brokers already works this way.
3. **MetaTables stops requiring the identifier** for tables that migrations manage. A table
   without one gets its table name as identifier, which the client already sends in that case.
4. **Existing tables keep the identifier they have** in the catalog, and it keeps working,
   until nothing looks a table up by it.

Step 3 needed one more change. A table renamed by mistake is caught because its identifier is
already in use. Without an identifier nothing would catch it, and the generated migration creates
a new, empty table while the rows stay in the old one. So `revision` and `upgrade` now compare
each new table without an identifier with the provider's tables that no model declares any more.
If one has more than half of its columns in the new table, they stop before any DDL. They
continue when a revision renames that table, or drops it in another revision than the one that
creates the new table, or when the new model has an identifier.

The client skill `metatables-concept-names` shows a library how to do its part.

### 6. Example queries

Auto Ontology uses example queries, which it calls custom analyses, as models when it writes
SQL for a question.

**The user writes the full SQL, including the Postgres table name.** MetaTables sends it as
written and fills nothing in. Auto Ontology refuses an example whose SQL names no table it
knows, and one whose name or SQL another example already has. A refusal is logged with the
table and the reason, and does not fail the deployment.

### 7. What a deployment does

1. **The migration Job creates the tables** and saves what they declare in MetaTables, as it
   does today. The two new attributes are saved with the rest.
2. **If Auto Ontology is not installed, nothing else happens.** The attributes have no effect,
   and a table without them is complete.
3. **If it is, MetaTables sends the concepts** with their tables, columns, foreign keys,
   attributes and links in one request (`POST /api/model/import?replace=false`). Auto Ontology
   does not have to read the database first, which it does once every 24 hours by default.
4. **Then it sets the tags, zones, owners and example queries**, which have their own routes.
5. **A later deployment sends everything again** and updates what differs. For a concept that
   already exists, the import sets which of the sent tables belong to it, and nothing else. Its
   name, description and attributes are updated through their own routes.

Rules for sending:

- **A table Auto Ontology has already read** is sent with the id Auto Ontology gave it.
  Otherwise the import is refused as a conflict. The import does not fill in the descriptions
  of such a table and its columns; they are sent as in ADR 0038.
- **A foreign key to another project's table** is sent together with that table and its
  concept, with the ids Auto Ontology gave them. Otherwise the whole import is refused. If Auto
  Ontology does not have that table yet, the foreign key is left out until a later deployment.
- **A table that already has a concept**, sent earlier or drafted by the AI step, keeps that
  concept, which is updated. It does not get a second one. If the AI step drafted one concept
  for each of several tables that share a name in the code, one is kept and the tables are
  taken out of the others. This happens the first time a table is sent. Later, MetaTables
  changes only the concept it sent for the table, so a concept that someone imports into Auto
  Ontology with the same table stays as it is.
- **A table is taken out of a concept** by sending that concept without it. This is also how a
  concept name removed from the code is handled. Auto Ontology cannot delete a concept, but one
  without tables no longer appears in its list or its search.
- **A refused concept does not stop the others.** Auto Ontology refuses an import as a whole,
  so the connector leaves out the concept it names and sends the rest again.
- **An id is never used for two things.** Auto Ontology finds what it has by every id it was ever
  sent, also after a rename. So an attribute's id comes from its concept and column, and a new
  concept gets a new id.
- **`replace=true` is never used.** It is the import's default, and it deletes every concept
  and metric in the database that the request does not mention. A test must fail if the
  client can send it.
- **An outage never fails a deployment.** The connector tries again, and the next deployment
  sends everything in any case.

**Every deployment triggers the sending.** The migration Job finalizes the provider's tables on
every deployment, also when nothing changed, and the API tells the connector each time.

### 8. The code is the source

**If someone edits one of these concepts by hand in Auto Ontology, the next deployment
overwrites the edit.** To change a concept, change the code.

An example query removed from the code is removed from Auto Ontology. Concepts, tags and
examples that people made there themselves are not touched. To tell them apart, the catalog keeps
what MetaTables sent for each table: the ids of its concept and of the ones it was in before, and
the tags, zones and examples it added.

### 9. What is not sent

**Metrics, certification and synonyms** are out of scope for now. Metrics and certification
stay by hand in Auto Ontology. Synonyms are written only by its AI step, and it has no route
to set them.

## What this changes in ADR 0038

| ADR 0038 | With this decision |
| --- | --- |
| Terms are authored in Auto Ontology. | A concept named in code comes from the code. Metrics, and concepts people add themselves, stay there. |
| MetaTables does not use the model import. | It does, only with `replace=false`. |
| The connector sends a table's descriptions when the table changes, and drops them if Auto Ontology has not read the table yet. | Every deployment sends, and a table with a concept does not have to be read first. |

Everything else stands: Auto Ontology is optional, applications do not configure it, access
stays in MetaTables, and only `ontology/client.py` knows Auto Ontology's routes.

## Consequences

- A project gets a concept only where someone writes its name. Projects already deployed get
  none until they do.
- Searches in Auto Ontology also return concepts such as logs and sync runs.
- A concept is reviewed in the pull request that changes its table.
- Table descriptions now reach business users. Some also say how the table is filled, such as
  "written by the first update that runs after the following 00:00 UTC".
- Every project that finds tables by identifier has to change: the ERP and CRM, banking,
  Google, and the schema checks of Alpaca, Binance and Hunch. MetaTables' own examples, tutorial
  and skills no longer teach identifiers.
- The Markets library also reads facts out of the identifier, such as the cadence in
  `IndexValuesTS.1d`, and has to take them from elsewhere.
- The AI step skips tables that already have a concept, so these concepts get no synonyms
  from it.
- MetaTables' catalog stores the two new attributes, which needs a system migration.
- MetaTables' account in Auto Ontology must have the `admin` role. There are only two roles,
  and a `viewer` cannot import, edit, or create tags and zones.
- Auto Ontology waits for its embedding model while it saves a concept, so a busy model makes
  the sending slow. A deployment must not wait for it.

## Implementation

- **Client.** `resolve_concept` checks the two attributes before any DDL. Finalization sends them
  only when they differ from the catalog, and sends null when the model no longer has them. An API
  that does not store them yet gets neither; the upgrade says so and continues.
- **Catalog.** System migration `0023_table_concepts` adds `concept_name`, `example_queries` and
  `ontology_sent` to `meta_table`. The last is the record of section 8. The API does not return
  it, and writing it is no change to the table.
- **Connector.** `ontology/concepts.py` builds and sends a project's concepts, and
  `ontology/client.py` has the routes. One background thread does it, so no request and no
  deployment waits. It starts 10 seconds after a project's last finalization request, because a
  large project is finalized in several. While Auto Ontology does not answer it tries again after
  10 seconds, 1, 5 and 15 minutes, then leaves it to the next deployment. What is refused is
  logged and not tried again.
- **A concept another project sent is never taken over**, also when the AI step had put tables of
  both projects in it. The first project to be deployed gets that concept, and the other's table
  leaves it for a concept of its own.
- **Only PostgreSQL and TimescaleDB** are sent.
- **A rename that needs a name another concept is giving up in the same deployment** is refused
  that time and done by the next deployment. Until then the table stays in the concept it has.
- **Two concepts that swap their names in one deployment** are both refused, every time. Each keeps
  its tables and its old name. Give one of them another name in a deployment of its own first.

**Owners are not built.** Auto Ontology lists people and groups only by display name, and an owner
can edit the concept. Two people can have the same name, so matching by it could give the wrong
person that right. It needs an identity that both sides know.

Tested on SQLite, with a stand-in that refuses what the real Auto Ontology refused in the live
test. Not run: the connector against a live Auto Ontology, and the system migration on other
engines.

## Alternatives rejected

- **One concept per table, named from its identifier.** A concept is not a table. It would
  make two concepts of the daily prices, called "Alpaca Connectors Stock Bars 1d Sip All" and
  "Alpaca Connectors Stock Bars 1d Iex Raw".
- **No concept for technical tables.** See [Why every table](#why-every-table).
- **Keeping the identifier next to the concept name.** Every table would have three names, and
  two of them nearly the same.
- **Giving `__metatable_identifier__` the new meaning.** It is unique and applications find
  tables by it, so neither shared nor improved names would work. MetaTables also ignores a
  changed identifier on an existing table, without a warning.
- **Requiring `application__concept`.** Tables that someone else owns have other names, and
  renaming an existing table is the user's decision.
- **A new attribute for the concept's description.** `__metatable_description__` already
  exists, and two copies drift apart.
- **A separate `Concept` class.** It would repeat what the table already declares.
- **One concept shared by several projects.** Alpaca orders and Binance orders are different
  things.
- **Leaving concepts to the AI step.** It drafts a concept once and never updates it, and
  people correct the result by hand in every Environment.
- **MetaTables filling in the table name in example SQL.** Writing the SQL is the user's job.
- **Each project calling Auto Ontology itself.** Every project would need its address and a
  credential that can edit every concept.

## Live test

### The design, with a throwaway script

Run with two price tables that share a concept name, a stock table with its own, and a table of
sync runs without one. A local model, `qwen3.8:27b`, did the AI step and answered the questions.

| Tested | Result |
| --- | --- |
| Concepts sent before Auto Ontology reads the database | Works. The later read changes nothing and adds no second table. |
| Concepts sent after it | Works with Auto Ontology's ids. Without them it is refused and nothing is created. |
| Tables that already had drafted concepts | Works. The drafts are updated, and the duplicate leaves the list and search. |
| Two tables, one concept | One concept with the attributes of both. Four questions that needed a price table all used the right one, three of them without an example query. |
| The AI step, with these concepts present | It did not change them. It drafted a concept only for the table of sync runs. |
| The same deployment again | Not one row of Auto Ontology's database changed. |
| An edit made by hand, also when certified | Overwritten. A tag and an example query added by hand stayed. |
| A second project using a taken name | That concept was refused and its other one arrived. The first project's were unchanged. |
| Example queries | Created, updated and removed. An unknown table or column is refused. |
| A foreign key to another project's table | Works only as described in section 7. |
| An API token of an `admin` account | Can import, and create tags, zones and example queries. |

Most of this was sent straight to Auto Ontology's backend; only the last row went through its web
service, which MetaTables uses.

### The finished code

Real migrations of a small ERP project and a second project, on PostgreSQL 17. The API sent the
concepts through Auto Ontology's web service with an API token.

| Tested | Result |
| --- | --- |
| A first deployment | It took 0.2 seconds. Its concepts were there 12 to 15 seconds after it started, 10 of them the intended wait. |
| Auto Ontology reads the database later, and a second deployment | No second table, and nothing changed. |
| Edits by hand | Overwritten. A tag and an example query added by hand stayed. |
| Changes in the code: a new concept name, a table moved to another concept, a label, a column, an example query | All arrived. Renamed concepts kept their id. |
| A wrong example query, and a name the other project uses | Refused alone, with a warning that names the table. |
| Auto Ontology down during a deployment | The deployment took 0.1 seconds. The concepts arrived with the next try. |
| An account without the role `admin` | Refused. The log says which role it needs. |
| The AI step had drafted five concepts | The four tables with a concept name are in the project's three concepts. The fifth draft stayed. The AI step ran again and changed none of them. |
| A table renamed by mistake | The command stops and writes nothing. |
| A table renamed in a revision | **Failed at first:** Auto Ontology refused all the project's concepts. Fixed: the concept keeps its id and gets the renamed table. |
| A concept renamed, and its old name used again for another one | **Would have failed** for the same reason, an id used twice. Fixed. |
| A renamed column and a dropped table | Work. The dropped table's concept leaves the list. |

Not tested: concept owners, large databases, TimescaleDB, and the system migration on MySQL and
SQL Server.

## Open points

- **Owners**, for the reason under [Implementation](#implementation).
- **What stays behind in Auto Ontology.** A concept without tables keeps its name, so another
  project cannot use it, and other concepts can still show it as linked. When a table moves to
  another concept, the old one keeps that table's attributes. When a table or column is renamed,
  the concept also keeps the old attributes. No route removes any of these.
- **A renamed or dropped table stays in its concept under its old name** until Auto Ontology reads
  the database again, by default once in 24 hours.
- **A project's copies of library tables**, such as `PortfolioEventLedgerTS.main` in Alpaca
  and Binance. If both inherited a concept name from the library, the second project would be
  refused.

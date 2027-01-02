# ADR 0038: Auto Ontology is deployed with the API, not installed with MetaTables

Date: 2026-12-21

Status: Accepted (2026-12-21). Amended 2027-01-02:
[this repository deploys Auto Ontology](#amendment-2027-01-02-this-repository-deploys-it).

Implementation status: the gateway (status, search, terms, deep search), the description
connector and the removal of ADR 0018's search are implemented, and since the amendment the
deployment of Auto Ontology itself and the choice of its AI model in the Admin. The metrics
route, the Admin's Ontology section for search, terms and metrics, and the
`ontology_steward` role are not. The Auto Ontology facts below come from reading
its source at commit `77a3412`; the amendment and its test use commit `5f426c3a`.

Owner: MetaTables API. The Analyst and the Admin use what the API exposes.

Amended by [ADR 0041](0041-a-project-declares-its-concepts-in-code.md): concepts named in a
project's code come from the code, and are sent with the model import, never with `replace`.

Supersedes [ADR 0018](0018-table-search.md) (table search). Related: [ADR 0007](0007-database-enforced-table-access.md),
[ADR 0020](../agent/0020-analyst-reads-as-its-requester.md),
[ADR 0021](../agent/0021-api-serves-the-analyst-tools-over-mcp.md),
[ADR 0024](0024-namespace-and-table-access-roles.md).

## Context

MetaTables exists to be the layer between an application and its database: it creates
and migrates tables, holds their contracts and identity, decides who may read and write
them, runs every statement as the person who asked, and records what produced each row.

Two things grew beside that core and are not part of it:

- **Search by meaning.** ADR 0018 added a search document per table, keyword ranking, a
  local embedding model and a background worker.
- **Business vocabulary.** Terms, synonyms, metrics and joins nobody declared are what
  people actually ask for. MetaTables has none of them, and building them would be a
  second product.

[Auto Ontology](https://github.com/NVIDIA/auto-ontology) (NVIDIA, Apache-2.0) is that
second product: it compiles a catalog into terms, synonyms, metrics and inferred joins,
embeds them, answers questions with SQL, and gives stewards a review UI. It does not
create or migrate tables, and its access model (zones) is not yet applied to its search
or chat routes.

## Decision

**MetaTables delegates vocabulary and search to Auto Ontology, and keeps identity,
access and execution. Auto Ontology is an optional part of deploying the API. It is not
part of installing `metatables`.**

| Level | What it contains | Auto Ontology |
| --- | --- | --- |
| The `metatables` package | Client, CLI, migrations, the API code | Never. Installing the package installs nothing of it. |
| A deployment of the API | The API service and its runtime database | Optional. The deployment runs Auto Ontology's API beside the MetaTables API, which finds it by name (amended 2027-01-02). |
| A consumer application | Its own code and `metatables` | Never. It configures nothing. |

![MetaTables owns tables, contracts, uids, access, SQL execution and authored descriptions. Auto Ontology owns terms, synonyms, metrics, inferred joins, embeddings, search and SQL writing, and reads the database itself. Authored descriptions flow out through a connector; search results and generated SQL flow back through a gateway that maps them by physical name, filters by visibility and runs SQL as the caller. The two are separate deployments joined only by HTTP.](0038-auto-ontology-boundary.svg)

### The boundary

| MetaTables owns | Auto Ontology owns |
| --- | --- |
| Creating and migrating tables | Terms and synonyms |
| Contracts and the table uid | Metrics (SQL attributes) |
| Namespaces, roles and grants | Inferred joins |
| Running SQL as the caller | Embeddings and search |
| Updaters, runs and production lineage | Writing SQL from a question |
| Descriptions an author wrote | The steward review UI |

MetaTables is the source. Auto Ontology holds a derived copy and never writes back to
the catalog.

### Search

MetaTables has no search of its own.

- **In a deployment without Auto Ontology:** tables are listed with name, namespace and
  label filters. Every `/ontology/` route answers `501` with
  `{"code": "ontology_not_deployed"}` and a message that says search needs Auto
  Ontology deployed with this API. The Analyst's `deep_search` returns that error, and
  the Analyst tells the person. Nothing falls back to another search.
- **In a deployment with it:** normal search is Auto Ontology's `POST /search/global-search`, and deep
  search is its question agent (`POST /api/chat/completions`). Both are reached only
  through MetaTables.

### The three parts MetaTables adds

1. **Connector.** Auto Ontology fills its own catalog by reading the database, as it is
   built to. MetaTables sends it only what an author wrote: after a table is finalized
   or patched, the connector sets the description of that table and its columns on
   Auto Ontology's catalog node (`PATCH /api/nodes/{id}`), marked certified so it is not
   generated over. MetaTables does not use Auto Ontology's model import: with `replace`
   it deletes every term and metric the document does not mention, and without it an
   existing row is never updated.
2. **Gateway.** Routes under `/ontology/` in the MetaTables API forward to Auto
   Ontology's public API with one service identity. The gateway is where access is
   applied; see below.
3. **Ontology section in the Admin.** Search, terms and metrics appear in the Admin
   through the gateway. Stewards open Auto Ontology's own UI to review and certify.

The Analyst's `deep_search` calls the gateway. The hosted API keeps serving the tools
over `/mcp` as in ADR 0021.

### Identity is the physical name

A result from Auto Ontology names a database, a schema and a table. The gateway maps it
to the MetaTable with that physical schema and table name. A name that matches no
MetaTable, or more than one, is dropped. Auto Ontology returns no identifier of ours:
its search results carry its own ids only.

### Access stays in MetaTables

- **What Auto Ontology may see.** It is one principal with one database login. A
  namespace owner grants it `metadata_viewer`, and `data_viewer` where sampling and
  query checks are wanted. The database refuses everything else.
- **What a caller may see.** The gateway keeps a result only when the MetaTable it maps
  to is visible to the caller.
- **Rows.** The gateway never returns rows or prose that Auto Ontology produced. Deep
  search returns the SQL the agent wrote and the visible tables it reads; the caller
  runs it through `/meta-tables/run-query/`, so ADR 0007 decides what comes back. SQL
  that names a table the caller cannot see is withheld. No SQL is parsed for this:
  every identifier in the text is compared with the physical table names in the
  catalog, so a column that shares a hidden table's name also withholds it.

### Where access is enforced, and its limits

Everything a caller receives passes the three rules above, so access through MetaTables
is unchanged. Three limits remain:

- **Auto Ontology's own UI.** Inside it a person sees everything Auto Ontology holds,
  because its zones are not applied to search or chat. Its address is therefore never
  public. It is reached only through MetaTables by holders of one deployment-wide
  role, `ontology_steward`, which an administrator grants. The role is deployment-wide
  on purpose: it cannot be narrowed to a namespace until Auto Ontology enforces zones.
  Its API tokens and MCP server are not exposed.
- **Text derived from rows.** Generated descriptions and sample values come from reading
  data. The gateway passes them only to a caller who holds `data_viewer` on that table.
- **Metrics.** A metric is shown only when every table its SQL reads is visible to the
  caller. A term lists only its visible tables.

How the role reaches Auto Ontology's sign-in is not verified.

### Code layout

All knowledge of Auto Ontology lives in one package, `metatables.api.ontology`. Deleting
that folder and its four lines in `main.py` removes the integration.

```text
src/metatables/api/ontology/
    __init__.py     register(service) adds the routes; start(service, sessions) starts the connector
    settings.py     address and service credential
    client.py       HTTP calls to Auto Ontology; its routes and field names appear only here
    connector.py    listens for table changes; sends authored descriptions
    access.py       maps results to MetaTables by physical name and applies visibility
    routes.py       /ontology/status, /ontology/search, /ontology/terms, /ontology/deep-search
```

The core knows nothing about the package. It raises one generic event,
`persistence.table_events`, after a commit that changed a table or its columns; the
connector listens to it. The package uses the core's request identity, visibility
predicate and table projection like any route module.

Rules, checked by the boundary guard:

- only `api/app/main.py` imports `metatables.api.ontology`;
- only `ontology/client.py` may import an HTTP client, and Auto Ontology's routes and
  field names appear only there;
- the package adds no catalog table and no system migration. Setting a description is
  idempotent, so a failed send is repaired by the next change, with no stored queue;
- `fastembed` and `py-rust-stemmers` may not return to `pyproject.toml`.

The Analyst's `deep_search` calls the gateway. The hosted API keeps serving the tools
over `/mcp` as in ADR 0021.

### Identity is the physical name

A result from Auto Ontology names a database, a schema and a table. The gateway maps it
to the MetaTable with that physical schema and table name. A name that matches no
MetaTable, or more than one, is dropped. Auto Ontology returns no identifier of ours:
its search results carry its own ids only.

### Access stays in MetaTables

- **What Auto Ontology may see.** It is one principal with one database login. A
  namespace owner grants it `metadata_viewer`, and `data_viewer` where sampling and
  query checks are wanted. The database refuses everything else.
- **What a caller may see.** The gateway keeps a result only when the MetaTable it maps
  to is visible to the caller.
- **Rows.** The gateway never returns rows or prose that Auto Ontology produced. Deep
  search returns the SQL the agent wrote and the visible tables it reads; the caller
  runs it through `/meta-tables/run-query/`, so ADR 0007 decides what comes back. SQL
  that names a table the caller cannot see is withheld. No SQL is parsed for this:
  every identifier in the text is compared with the physical table names in the
  catalog, so a column that shares a hidden table's name also withholds it.

### Where access is enforced, and its limits

Everything a caller receives passes the three rules above, so access through MetaTables
is unchanged. Three limits remain:

- **Auto Ontology's own UI.** Inside it a person sees everything Auto Ontology holds,
  because its zones are not applied to search or chat. Its address is therefore never
  public. It is reached only through MetaTables by holders of one deployment-wide
  role, `ontology_steward`, which an administrator grants. The role is deployment-wide
  on purpose: it cannot be narrowed to a namespace until Auto Ontology enforces zones.
  Its API tokens and MCP server are not exposed.
- **Text derived from rows.** Generated descriptions and sample values come from reading
  data. The gateway passes them only to a caller who holds `data_viewer` on that table.
- **Metrics.** A metric is shown only when every table its SQL reads is visible to the
  caller. A term lists only its visible tables.

How the role reaches Auto Ontology's sign-in is not verified.

### Code layout

All knowledge of Auto Ontology lives in one package, `metatables.api.ontology`. Deleting
that folder and its four lines in `main.py` removes the integration.

```text
src/metatables/api/ontology/
    __init__.py     register(service) adds the routes; start(service, sessions) starts the connector
    settings.py     address and service credential
    client.py       HTTP calls to Auto Ontology; its routes and field names appear only here
    connector.py    listens for table changes; sends authored descriptions
    access.py       maps results to MetaTables by physical name and applies visibility
    routes.py       /ontology/status, /ontology/search, /ontology/terms, /ontology/deep-search
```

The core gives the package four things and knows nothing about it:

- a `table_changed` event, raised after a table is finalized, patched, renamed or
  deleted (it replaces the search document rebuild that ADR 0018 hooked there);
- the visibility check `list_tables` already uses;
- the run-query operation;
- the request identity.

Rules, checked by the boundary guard:

- only `api/app/main.py` imports `metatables.api.ontology`;
- the package imports nothing from the core beyond the four things above;
- the words "ontology" and "auto_ontology" appear in no other source module;
- the package adds no catalog table and no system migration. Setting a description is
  idempotent, so a failed send is repaired by the next change, with no stored queue;
- the published package gains no dependency. Auto Ontology is in the dependency group
  `ontology`, which only the deployment image installs (amended 2027-01-02).

The Analyst's `deep_search` calls `/ontology/search/` for each phrase and
`/ontology/deep-search/` for a question, like any other route. The Admin
shows its Ontology section when the API reports that Auto Ontology is deployed.

### Descriptions have one source each

- A managed table's description and column descriptions are authored in MetaTables and
  pushed. Auto Ontology does not generate over them.
- Terms and metrics are authored in Auto Ontology.
- An external table with no description shows Auto Ontology's generated one, read
  through the gateway. MetaTables does not store a copy.

### Dependencies

- The `metatables` package gains no dependency on Auto Ontology. The API talks to it
  over HTTP, and only when the deployment configures an address.
- `metatables` is one distribution with one dependency list: the client and the API ship
  together, because local development runs the same API (ADR 0001). So `fastembed` and
  `py-rust-stemmers` leave every install, not only the API image.
- Auto Ontology runs as its own service, with its tables in a schema of the runtime database.
  This repository's workflow deploys and migrates it (amended 2027-01-02).
- The Python client and consumer applications are unaffected: they depend on
  `metatables` only.

### What MetaTables removes

The `search/` backend package, the table search and search document routes, the client's
`MetaTable.search` and the CLI's `search` command, the search document and vector
tables (dropped by system migration 0022), the embedding worker and the
`METATABLES_SEARCH_EMBEDDINGS` setting. Column search stays: it is a catalog filter on
column names, not a ranker.

## Consequences

- MetaTables stops maintaining a ranker, an embedding model and a worker, and never
  builds vocabulary, metrics or a steward UI.
- A deployment without Auto Ontology has no search, only filtered listing, and says so
  with `ontology_not_deployed`.
- Normal search becomes a substring match. A question phrased by meaning ("bond
  prices") finds a table only through deep search, which takes tens of seconds.
- Deep search returns SQL, not a ranked list of tables. Finding a table by meaning reads
  the tables out of that SQL.
- Auto Ontology's agent runs exploratory queries with its own login while it writes SQL.
  Namespace owners decide that by granting or withholding `data_viewer`.
- A renamed table is a deleted table and a new one to Auto Ontology, so the terms and
  metrics attached to it there are lost. MetaTables keeps the uid (ADR 0037) and its own
  metadata. Auto Ontology tracks keeping edits across re-reads in its issues 258 and 259.
- A table Auto Ontology has not read yet is not found by search.

## Amendment (2027-01-02): this repository deploys it

[Issue 220](https://github.com/MainSequenceCorp/MetaTables/issues/220): every search of the
Production deployment answered `501`, because nothing deployed Auto Ontology. It is not a
separate project to operate. It is another API in this repository, in the same workflow.

| Part | Where | What it does |
| --- | --- | --- |
| API | `api/auto_ontology/` | Auto Ontology's own API, without its web page. |
| Migration Job | `jobs/upgrade_auto_ontology.py` | Prepares Auto Ontology's tables before each of its rollouts. |
| Refresh Job | `jobs/refresh_auto_ontology.py` | After each rollout and daily: Auto Ontology reads the shared tables, then MetaTables sends descriptions and concepts. |

**Who may call it.** Auto Ontology expects a trusted gateway in front of it. Its API here is
that gateway: it asks the platform who is calling and lets in only the APIs and Jobs of its
own branch. People and the Analyst are refused, because Auto Ontology does not know who may
see which table. The MetaTables API finds the release by name (`METATABLES_ONTOLOGY_RELEASE`),
and the platform supplies each call's address and credential. `METATABLES_ONTOLOGY_URL` and
`METATABLES_ONTOLOGY_TOKEN` remain for an Auto Ontology elsewhere.

**When it is asleep.** MetaTables calls it with the SDK's `ResourceRelease.request`, which starts
a sleeping release and sends the request once it is ready. A release that fell asleep between two
calls is recognized, and a request that is safe to repeat is sent again. A search waits at most
110 seconds in all and then answers `503 ontology_starting` with `Retry-After`; the connector and
the refresh Job use the SDK's own limit and try again.

**What it may see.** The refresh Job reads the runtime database with the read-only login
MetaTables gives this branch. So a namespace's owner shares it with this repository's branch
as `data_viewer`. Auto Ontology lists only tables it can select from, so `metadata_viewer`, as
written above, is not enough. The read takes names, columns and keys, and no rows. It is limited
to the schemas of registered tables, because every login can read TimescaleDB's internal
tables and Auto Ontology stops at them.

**Where it keeps its tables.** In the database MetaTables uses, so a deployment needs no second
database and no second Secret. Auto Ontology expects a database to itself, so:

- All its tables, also those of its web page, are in the schema `auto_ontology`. The name is reserved
  for namespaces, registrations and imports.
- It connects as `mt_auto_ontology`, which can use that schema only: no application table, no catalog
  table, no role of MetaTables. The migration Job creates the login with a limit of 40 connections.
  Its password derives from the runtime login's, like those of Users.
- The security check skips the schema. Otherwise it would let every caller's login enter it, and it
  holds the names and descriptions of tables that not everyone may see.
- Its migrations run with an `env.py` of ours. Auto Ontology's sets the search path of the login it
  runs as. The extension `pg_trgm` and its indexes, which only make names faster to find, are left
  out: an extension belongs to the whole database.
- The places in Auto Ontology that name the schemas `public`, `frontend` and `vdb` are replaced in
  `database.configure()`, and a test checks that the pinned version still has them.

*Accepted:* its API and Jobs can read the Secret of the runtime database. The limited login protects
against what Auto Ontology does, not against someone who changes its code in this repository.

**Identity.** Auto Ontology forgets a table that a read does not list and gives it new ids
later. A project's concepts are sent without any grant (ADR 0041), so the Job lists the tables
sent with them too. A second refresh changes nothing.

**Descriptions.** The connector sends a description when a table changes, and only if Auto
Ontology has read the table. The refresh Job sends every one that differs.

**The AI model is a subscription an admin chooses.** Search by words, terms and concepts need no
model. Questions do. In the Admin, an admin picks a subscription or key that is signed in on the
platform, and a model. Until then questions answer `502` saying so, and no table name leaves the
deployment.

- *The platform holds the sign-in.* Auto Ontology asks the platform for each model call and names the
  credential. Its own client, which needs a key and defaults to a public service, is given an address
  on its own machine where nothing listens.
- *The person who chooses gives the permission.* The Admin, as the signed-in person, lets Auto
  Ontology's workload User use that credential, and takes it back when the choice fails, changes or
  ends. The platform decides whether that person may. The choice is one row in Auto Ontology's own
  table of settings.
- *No query runs.* Auto Ontology's question loop runs with no database connection. The model can search
  the catalog and submit SQL, which is checked against the schema. So the model gets the question and
  the names, types, keys and descriptions of every table Auto Ontology has read, and no row. The
  gateway still withholds SQL that names a table the caller cannot see.
- *Tools as text.* The platform's model calls take text and a reply schema, and no tools. `questions.py`
  describes the tools in the text and asks for the name of one and its arguments.
- *Search inside a question* goes by words. The platform offers no embeddings, and Auto Ontology
  otherwise finds nothing for a phrase. The functions replaced for this are named in
  `questions.prepare()`, and a test checks that the pinned version still has them.
- *Time.* A question has 95 seconds in Auto Ontology, within the 110 of the request. Near the end the
  model is told to submit what it has.
- *Accepted:* one subscription serves everyone, and a workload that may use a credential can also
  receive it from the platform, so whoever can change Auto Ontology's code could copy it.

**What is copied.** Auto Ontology's package leaves out its migrations and does not start without
them. They are copied unchanged, with their license, to `api/auto_ontology/migrations`; only
`env.py` is ours. Its API
also reads four tables that its web page creates; `database.py` creates those.

**What it costs.** The deployment image goes from 102 to 202 packages, and pandas, pillow and
protobuf move to the versions Auto Ontology allows. The published package is unchanged.

### Test of the amendment

On 2027-01-02, on PostgreSQL 17.12 and on PostgreSQL 14.24 with TimescaleDB 2.10.2: the real
MetaTables API in hosted mode, both Jobs and Auto Ontology at `5f426c3a`, each in its own
process. The platform (identities, Secrets, calls to a release) was replaced by fixed answers.
Those runs still gave Auto Ontology a database of its own. All but the hypertable was then repeated in one shared
database on PostgreSQL 16.15 without TimescaleDB, with the last five rows added.

| Checked | Result |
| --- | --- |
| Search and the Analyst's `deep_search` for "Sales Order" | The table, its concept and its foreign key to `customer`. |
| A person without access searches a table's name, column and description | Nothing, by either path. |
| A table whose namespace is not shared with the branch, and that has no concept | Not in Auto Ontology, also for an administrator. |
| A second refresh | Not one id or description changed, and no duplicates. |
| A hypertable with five chunks | One table. |
| Statements of the Job's login | None reads a row of an application table. |
| A person, the Analyst and another repository's API call Auto Ontology directly | `403`. |
| A question, with scripted model replies in the platform's format | The tables are found by words, a wrong column is refused, the corrected SQL is returned. No stored value is in any model call. |
| A question about a table the caller cannot see | Withheld, and the table is not named. |
| Choosing, a refused model, changing and stopping, from the Admin page | The permission follows the choice; a refused one leaves the working choice in place. |
| Auto Ontology's login reads an application or catalog table, creates a schema, takes another role | Refused by the database. |
| A person's or an administrator's SQL reads the schema `auto_ontology` | Refused by the database. |
| The security check after Auto Ontology is deployed | Nothing to repair, and nobody else may enter the schema. |
| Preparing a second time | Nothing changes. |
| A new password for the runtime login | The migration Job gives Auto Ontology's login its new one. |

No real model was asked, so how good and how fast the answers are is not measured.

The platform's image recipe (its `pip` steps) and its API launcher also ran locally: the
libraries install offline and agree with each other, and the API becomes ready and answers `401`
without an identity. It has not run on the platform itself.

## Open points

- [auto-ontology issue 1228](https://github.com/NVIDIA/auto-ontology/issues/1228) asks
  for SQL without execution. With it, Auto Ontology needs no `data_viewer` grant at all.
  This decision does not depend on it.
- This first implementation has no metrics route, no Admin section and no steward
  role; see Implementation status.
- Which of its row-reading compile steps stay on is a setting of each deployment.

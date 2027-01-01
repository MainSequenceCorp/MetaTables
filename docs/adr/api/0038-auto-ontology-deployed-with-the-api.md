# ADR 0038: Auto Ontology is deployed with the API, not installed with MetaTables

Date: 2026-12-21

Status: Accepted (2026-12-21).

Implementation status: the gateway (status, search, terms, deep search), the description
connector and the removal of ADR 0018's search are implemented on development against
a stand-in Auto Ontology. The metrics route, the Admin's Ontology section and the
`ontology_steward` role are not. The Auto Ontology facts below come from reading
its source at commit `77a3412`. Only the description connector has been run against it, in the
[live test of ADR 0041](0041-a-project-declares-its-concepts-in-code.md#live-test).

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
| A deployment of the API | The API service and its runtime database | Optional. The deployment runs Auto Ontology's services beside the API and gives the API their address and a credential. |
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
- `pyproject.toml` gains no dependency.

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
- Auto Ontology runs as its own services with its own PostgreSQL (pgvector) and its own
  model endpoints. MetaTables does not deploy, upgrade or migrate it.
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

## Open points

- The gateway has not been run against a live Auto Ontology.
- [auto-ontology issue 1228](https://github.com/NVIDIA/auto-ontology/issues/1228) asks
  for SQL without execution. With it, Auto Ontology needs no `data_viewer` grant at all.
  This decision does not depend on it.
- This first implementation has no metrics route, no Admin section and no steward
  role; see Implementation status.
- Which of its row-reading compile steps stay on is a setting of each deployment.

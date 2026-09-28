# Architecture and glossary

MetaTables makes physical database tables discoverable and usable through a
catalog with explicit identity, contracts, and permissions. It has two principal
surfaces: the installed Python client and the MetaTables API.

```mermaid
flowchart LR
    Application[User application] --> Client[MetaTables Python client]
    Client -->|HTTP| API[MetaTables API]
    Client --> SDK[Main Sequence SDK]
    API --> SDK
    API --> Services[Shared authorization, contracts and workflows]
    Services --> Catalog[Configured catalog engine]
    Services --> Adapter[Database communication and dialect adapter]
    Catalog -->|local| SC[SQLite catalog]
    Catalog -->|hosted| PC[PostgreSQL catalog]
    Adapter -->|local| ST[SQLite application tables]
    Adapter -->|hosted| PT[PostgreSQL or Timescale tables]
    API -->|Authorized migration target| Client
    Client -->|Common Alembic runner| Adapter
```

The API uses FastAPI for HTTP and SQLAlchemy/Alembic for its catalog. Physical
operations share preparation and lifecycle logic across database adapters. The client also uses SQLAlchemy, but
for a different purpose: describing the user's application tables.

| Concept | Meaning |
| --- | --- |
| Catalog | The API's database of resources, table contracts, grants, membership, update state, and operation history. |
| Physical table | The relation containing application rows, identified by a DataSource, SQL schema, and table name. |
| DataSource | The API-selected physical storage binding. Hosted sources obtain current connection material through the SDK; local workspaces use API-owned SQLite files. |
| Effective scope | A platform Environment when hosted, or an API-owned local workspace when local. The runtime descriptor identifies which kind applies. |
| MetaTable | A catalog identity bound to a physical table and its relational contract. |
| SQLAlchemy authoring model | A user-defined class describing the shape and metadata of an application table. |
| Table contract | A versioned description of physical binding, columns, indexes, foreign keys, and optional time-index metadata. |
| TimeIndexMetaTable | A MetaTable whose rows have an ordered time-first observation coordinate. |
| TimeIndexTableUpdater | Python logic that produces incremental rows for an existing time-index table. |
| Update node | A catalog record for one configured producer and its output table. The client resource is `TimeIndexTableUpdate`. |
| Update details / run | Current mutable execution state / a particular recorded execution. |
| TimeIndexTableRef | A read-only reference to existing output; it does not construct or execute its producer. |
| Migration provider | A selected Alembic stream, table models, metadata, and catalog registry binding. |
| Physical-operation journal | Durable records used to coordinate catalog and physical effects across separate databases. |

## Three representations of a table

A user defines `class Account(PlatformManagedMetaTable, Base)` to author storage.
After registration, `metatables.MetaTable` represents its HTTP resource. Inside
the service, `api.backend.persistence.models.MetaTable` is the catalog ORM row.
They describe the same resource at different boundaries; they are not interchangeable.
Client applications import `metatables`, not the API persistence models.

## Ownership

The SDK owns platform authentication, identity, repository/Environment context,
DataSource directory and connection access, and caller-proof verification.
MetaTables owns catalog membership facts, resource authorization, table contracts,
SQL execution, schema lifecycle, update orchestration, and local storage engines.

All ordinary reads and writes go through the API. Application-table Alembic
migrations use the common authorized migration-target workflow: scoped credentials
for PostgreSQL, or the API-selected SQLite file on the same filesystem.
Local storage selection happens behind the API, after authorization and lifecycle admission.

There are two migration histories: **catalog migrations** evolve the service's
own database; **application-table migrations** evolve a user's tables through a
selected provider. Neither substitutes for the other.

# Architecture and dependency boundaries

The distribution has two public surfaces. `src/metatables` is the installed
client, authoring helpers, migrations, updaters, and readers. `src/metatables/api`
contains the HTTP service, catalog, domain rules, and physical storage operations.
Client applications import `metatables`; server modules use `metatables.api` and
bundled examples use `metatables.examples`. Package discovery is restricted to
`src`, so the wheel owns only the `metatables` top-level package.

`api/metatables/main.py` is a file entrypoint for the platform deployment workflow.
It imports the namespaced server and is omitted from the wheel. So are
`api/metatables_analyst`, `api/auto_ontology` and `jobs`. There are no
top-level `api` or `examples` compatibility packages: applications can own those
names independently, including when they launch the installed MetaTables CLI.

| Directory | Owns |
| --- | --- |
| `src/metatables/api/app` | FastAPI routes, dependency wiring, HTTP errors, local launcher admission. |
| `src/metatables/api/backend/domain` and `contracts` | Storage access constraints, lifecycle, permission decisions, payload normalization. |
| `src/metatables/api/backend/persistence` | Catalog ORM, queries, grants, membership, journals, update state. |
| `src/metatables/api/backend/integrations` | SDK adapters and physical operations with PostgreSQL and SQLite communication adapters. |
| `src/metatables/api/backend/backends` | DatabaseBackend contract, engine registry, catalog, table and SQL implementations. |
| `src/metatables/api/backend/migrations` | Catalog schema history. |
| `src/metatables/models` | Table authoring and the API resource clients, one module per resource (`meta_table.py`, `time_index.py`, `updates.py`, `data_source.py`, `namespace.py`), their records (`payloads.py`, `impact.py`, `search.py`, `statistics.py`) and the shared HTTP base (`base.py`). |
| `src/metatables/client` | Calls to the API: endpoint resolution, transport, transfer budgets, uploads and the runtime context. |
| `src/metatables/contracts` | Records and rules the client and the API share; no I/O. |
| `src/metatables/local` | The laptop runtime's files, locks, connection file and run logs. |
| `src/metatables/analyst` | The Analyst's read tools (`analysis.py`) and the local session's caller (`local.py`). |
| `src/metatables/api/ontology` | The `/ontology/` routes: calls to Auto Ontology, what is sent to it, and leaving out what the caller cannot see. Only this package calls it. In `src`, only `app/main.py` imports it. |
| `api/auto_ontology` | Auto Ontology's API as this repository deploys it: who may call it (`service.py`), its schema, login and migrations (`database.py`, `migrations/`), and questions with the chosen AI subscription (`questions.py`). |
| `src/metatables/migrations` | Application provider lifecycle and scoped Alembic access. |
| `src/metatables/updaters` | Producer execution and configuration hashing. |

## Package layout

`src/metatables/` holds packages, one per concept ([ADR 0030](../adr/client/0030-package-layout-and-public-imports.md)).
Only `__init__.py` and `_build.py` are modules at its root, and `scripts/check_boundaries.py`
rejects any other. Applications import from `metatables`; `metatables.__all__` is the
public API, and the modules inside a package can move without breaking an application.
The packages this record created have empty `__init__.py` files, so code inside the
project imports the module that defines a name.

The API imports client code only from `metatables.contracts`, `metatables.local` and
the module `metatables.analyst.analysis`. `metatables.analyst.local` loads the client,
so the API does not import it.

## SDK boundary

Use SDK imports for identity, independent Git source facts, sessions and token
refresh, DataSource directory/runtime access, and caller-proof verification.
Do not implement platform HTTP routes, token exchange, or signing-key retrieval
inside this project. A DataSource display lookup uses directory metadata; it must
not fetch runtime credentials. A physical operation obtains current material
only after catalog authorization and checks the selected source's storage access mode.
The engine registry binds the shared `DatabaseBackend` contract. Optional database
features, such as the installed TimescaleDB extension, are checked on that source
at invocation; there is no static DataSource feature or permission flag registry.

The API owns local scope and SQLite storage policy. The SDK provides independent
Git facts and authenticated identity. Neither the SDK nor ordinary client
operations open local table files; the authorized Alembic migration adapter is
the sole client database connection path.

The API can import the data-only updater configuration contract and SDK capability
check from `metatables`. It must not import updater execution or resource clients.
The client imports API internals only in the explicit `serve` command. Tests may
compose both sides to verify the actual wire contract.

`python -m scripts.check_boundaries` checks these import directions, dependency
ownership, and retired project references. Additions to the SDK module allowlist
require an ownership decision, not simply a new import entry. It is a static
regression guard, not a proof that arbitrary dynamic code cannot contact a host.

Compatibility values such as the default Alembic registry namespace, internal
role prefix, and local SQLite filename remain stable because they can identify
existing storage. They are MetaTables values and do not require another project's
source tree. Application examples put their tables in a
namespace of their own.

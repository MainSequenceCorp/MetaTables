# Architecture and dependency boundaries

The distribution has two public surfaces. `src/metatables` is the installed
client, authoring helpers, migrations, updaters, and readers. `api` is the HTTP service, catalog, domain rules, and physical storage
operations. Client applications import `metatables`.

| Directory | Owns |
| --- | --- |
| `api/app` | FastAPI routes, dependency wiring, HTTP errors, local launcher admission. |
| `api/backend/domain` and `contracts` | Storage access constraints, lifecycle, permission decisions, payload normalization. |
| `api/backend/persistence` | Catalog ORM, queries, grants, membership, journals, update state. |
| `api/backend/integrations` | SDK adapters and physical operations with PostgreSQL and SQLite communication adapters. |
| `api/backend/backends` | DatabaseBackend contract, engine registry, catalog, table and SQL implementations. |
| `api/backend/migrations` | Catalog schema history. |
| `src/metatables/models.py` | API resource clients and MetaTables-specific DataSource behavior. |
| `src/metatables/migrations` | Application provider lifecycle and scoped Alembic access. |
| `src/metatables/updaters` | Producer execution and configuration hashing. |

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
source tree. Application examples use explicit application-prefixed names.

# Stage 1 baseline and checkpoint

Baseline captured 2026-09-26:

| Repository | Revision | Baseline |
| --- | --- | --- |
| Django `tdag-django` | `b5b1e0b3a78f619f4a9de3756d22058fad59458a` | TS Manager source, routes, and existing documentation. |
| This MetaTables project | `55cf530008e7a622ef8dc5dec7a33d0872c6b55d` | FastAPI hello scaffold, before Stage 1 edits. |

At baseline, this project's worktree already had deletions of
`scripts/test_script.py`, `src/data_nodes/__init__.py`, and
`src/data_nodes/nodes.py`. Stage 1 work preserves those unrelated deletions.
The Django worktree had an unrelated untracked Pod Manager ADR; it is also
outside this task.

The backend now has the independent catalog, neutral relational contract
normalization, table and update records, local members/Teams, object grants,
Namespace propagation, labels, and a physical-operation journal. The API
verifies ADR-0046 caller assertions in hosted mode and uses authenticated SDK
identity in isolated local mode. A small set of data routes is protected by
the local actor resolver. The wider client-to-service implementation work remains
open; the [client operation map](../python_package/http_operation_map.md) tracks it.

## Data safety and current checkpoint

No Django TS catalog migration, hard cut, production DDL, physical table
deletion, or physical row deletion is part of the current checkpoint. Existing
physical tables and their rows must be preserved at eventual cutover.

On 2026-09-27, Django `connections.0011_datasourceruntimegrant` was applied to
the development database. The named local `metatables_stage1` catalog was
upgraded through `0008_local_actor_membership`. A second, uniquely named
disposable PostgreSQL catalog was migrated from empty to that same revision;
its 23 tables matched the model inventory, then it was removed. The package
wheel and source distribution contain the current API and migrations. Focused
actor, package, and migration tests pass.

The Django DataSource grant endpoint and the MetaTables adapter are
implemented. Isolated local physical tests created and removed synthetic
tables and roles in `metatables_stage1_physical`. No physical operation is yet
exposed through a complete authorized public client workflow. The target
release does not exist in the development Django database, so a live
release-to-DataSource grant, gateway assertion canary, and deployed TLS checks
remain open. Existing `fapi` release UID DNS is reused; no DNS change was made.

The extracted client under `src/metatables/` uses `mainsequence` for platform
authentication and generic transport. The backend under `api/` owns its
catalog, permissions, and physical behavior and has no Django ORM imports.
See [ADR 0006](../adr/0006-client-api-code-ownership.md). The latest full
repository suite had 124 passes and one
deliberate client-to-service coverage failure; the new focused tests pass,
but the full coverage gate and deployed integration remain open.

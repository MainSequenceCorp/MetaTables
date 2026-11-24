# ADR 0030: Package layout and one public import path

Status: Proposed.

Implementation status: implemented on development. The non-container tests pass; the
container engine matrix has not been run.

Owner: MetaTables client. The API is affected only through the list of client
packages it may import.

Related decisions: [ADR 0003](0003-api-endpoint-resolution.md) (endpoint resolution,
whose module moves) and [ADR 0021](../agent/0021-api-serves-the-analyst-tools-over-mcp.md)
(the Analyst tools, whose module moves).

## Decision

1. Applications import from `metatables` and from nowhere else in the modules this
   record moves. `metatables.__all__` is the public API.
2. `src/metatables/` holds packages, one per concept. The only files at its root are
   `__init__.py` and the packaging files (`_build.py`, `_admin_source.json`,
   `_client_skills/`).
3. A moved module leaves nothing behind: no alias module, no `__init__.py` that
   re-exports names, no import hook, no "moved to" error. The new packages have empty
   `__init__.py` files and internal code imports the module that defines a name.
4. `models.py` is split into modules inside `models/`.
5. The boundary check allows the API to import two client packages and one module by
   name, and rejects a new `.py` file at the root.

## Context

`src/metatables/` has 29 modules at its root, besides `__init__.py` and `_build.py`,
next to seven packages. They are not one
concept: table authoring, the HTTP client, records shared with the API, the laptop
runtime, updater internals and the Analyst tools sit side by side.

Three things produced this:

- The package arrived flat. 24 of the root modules date from its first four days
  (2026-09-26 to 2026-09-30). Only what was already a subsystem got a package: `api/`,
  `cli/`, `updaters/`, `migrations/`.
- The boundary check works per file. `scripts/check_boundaries.py` lets the API import
  a client module only if its exact name is in `SHARED_MODULES`. Each time the client
  and the API had to share something, the change that passed the check was one more
  root file and one more name in that list. Seven root modules exist for this reason.
- The public API was never fixed. `metatables.__all__` exports 10 of the 38 names that
  applications import from these modules, so 19 repositories import the modules
  themselves (146 files; `endpoint` alone in 18 repositories).

`models.py` has the same problem inside one file: 5,306 lines holding the HTTP base
class, about 35 request and response records, the resource classes and their errors.

## Layout

| Package | Holds | Modules that move in | API may import |
| --- | --- | --- | --- |
| `contracts/` | Records and rules shared by client and API; no I/O | `transfer_contract`, `runtime_contract`, `log_contract`, `update_configuration_contract`, `storage_layout_contract`, `envelope_contract` (each loses the `_contract` suffix), `statistics_keys`, `sdk_compat` (as `sdk`) | yes |
| `client/` | Calls to the API | `endpoint`, `transport`, `transfer`, `upload`, `runtime_context`, `runtime` | no |
| `models/` | Table authoring and the resource classes | `models` (split, see below), `sqlalchemy_contracts`, `dtype_codec`, `schema_names`, `hashing`, `pydantic_metadata`, `encryption` | no |
| `local/` | The laptop runtime's files and connection | `local_connection`, `local_files`, `local_run_logs` (each loses the `local_` prefix) | yes |
| `updaters/` (exists) | Updater execution | `time_index_table_refs`, `future_registry`, `instrumentation`, `run_logging`, which only updaters use | no |
| `analyst/` (exists) | The Analyst's read tools | `analysis`; the package's own code, which loads the client, becomes `local` | `analysis` only |

`api/`, `cli/`, `migrations/`, `compiled_sql/` and `examples/` do not change.

`models.py` becomes ten modules: `base.py` (the HTTP base class, its errors and the
request helpers every resource shares), `payloads.py` (request and response records),
`impact.py`, `data_source.py`, `namespace.py`, `meta_table.py`, `statistics.py`,
`time_index.py`, `updates.py` (table updates and runs) and `search.py`. At import
time each imports only the ones before it in that list. Statistics are a module of their own because
time-index tables and table updates both need them, and table updates need time-index
tables.

Resources call the API as `base.make_request` and `base.data_request`, looked up on
`base` at call time. A test that replaces one there reaches every resource, as it did
when all of them were one module.

A module with no importer when it is reached is deleted, not moved.

## Public API

`metatables.__all__` gains the names applications already use and are meant to use:

- endpoint: `api_endpoint_scope`, `resolve_api_endpoint`, `reset_api_endpoint`,
  `ApiResolutionError`;
- runtime: `RuntimeContext`, `get_runtime_context`;
- encryption: `Keyring`, `set_keyring_source`, `forget_keyrings`, `column_context`,
  `encrypt_value`, `decrypt_value`, `is_envelope`;
- transfer errors: `TransferDeadlineError`, `TransferLimitError`,
  `TransferRetryExhausted`, `TransferConflictError`, `TransferOutcomeUnknown`;
- local development scripts: `running_server`, `read_development_client`,
  `publish_development_client`, `clear_development_client`, `server_file`,
  `local_storage_root`, `process_lock`.

Applications showed later that they need these too (issue 160, from ms-markets):

- dtype tokens: `DATE`, `TIMESTAMP_TZ`, `LOCAL_DATETIME_NAIVE`, `STRING`, `UUID_TOKEN`,
  `JSON`, `JSONB`, `BOOL`, `INT16`, `INT32`, `INT64`, `FLOAT32`, `FLOAT64`, `NUMERIC`,
  and `sqlalchemy_type_to_token`, which maps a column type to its token;
- tests: `use_runtime_context(context)`, a context manager that every lookup of the
  runtime answers with `context`, so a test sets the client's runtime without
  patching a package module.

Names that start with an underscore are not exported. Two applications import one each
in a test (`_payload_json`, `_resolve_namespaces`); those tests change. Any other
internal name an application imports today is exported only if that application shows
it needs it.

`metatables.migrations`, `metatables.updaters` and `metatables.compiled_sql` keep the
entry points the guides document. This record does not move them.

## Order

Each step is one commit on `development` that passes the checks, and all three ship in
one release.

1. **Export the public names.** Add them to `metatables.__all__` and regenerate
   `docs/reference/python.md`. Nothing moves yet, so an application can change its
   imports to `from metatables import ...` before or after it upgrades.
2. **Move the root modules.** `git mv` every module into its package, rewrite the
   imports in `src/`, `tests/`, `scripts/`, the guides and `.tau/`, and change the
   boundary check: `SHARED_MODULES` becomes two packages and the Analyst's tools
   module, `DISPLAY_PROVENANCE` gets the new paths, and a root `.py` file other than `__init__.py` and `_build.py`
   fails. `models.py` moves whole, as `models/resources.py`. Update
   `architecture-and-boundaries.md` and `AGENTS.md`.
3. **Split `models.py`.** Divide `models/resources.py` into the modules above. No name
   changes and no behavior changes: all 118 definitions are identical before and after.

The four import cycles that function-level imports hide today (`runtime_context` and
`models`, `transport` and `runtime_context`, `sqlalchemy_contracts` and `models`,
`hashing` and `updaters`) stay function-level imports. Removing them is separate work.

## Consequences

- The API imports `metatables.analyst.analysis` only. `analyst/__init__.py` used to
  hold the local session's caller, which imports the client; a package's `__init__.py`
  runs before any of its modules, so that code is now `analyst/local.py`.
- An application that imports a moved module fails at import with Python's own
  `ModuleNotFoundError` after it upgrades. The fix is one line per import:
  `from metatables import <name>`. The client skills state the rule and the release
  notes list the names.
- 146 files in 19 repositories change, 103 of them in two repositories. Step 1 lets
  them change first.
- Later moves inside a package break no application, because no application imports
  a package's modules.
- The root cannot fill up again, because the check rejects a new root module and a
  shared record has an obvious home in `contracts/`.

## Verification

No containers: `scripts/check_boundaries.py`, `scripts/check_docs.py`,
`scripts/check_distribution_sources.py`, a wheel build whose contents are inspected,
ruff, and the non-container tests once, since every module moves.

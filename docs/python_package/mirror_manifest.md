# Stage 2 SDK mirror manifest

Status: in progress. This is an inventory and source-file mirror, not a completed or tested client.

The destinations below reflect the implemented ownership boundary in [ADR 0006](../adr/0006-client-api-code-ownership.md). The inventory tracks source files; it does not establish behavioral parity or a working HTTP transport.

## Baseline

- Source: `mainsequence-sdk` revision `a91d171ea97bf3d974037a578c53de1262007ff5` on its existing `metatables_removal` branch, clean working tree at the Stage 2 inspection.
- Target: MetaTables project revision `55cf530008e7a622ef8dc5dec7a33d0872c6b55d` on `main`, with uncommitted Stage 1 work and three pre-existing deletions; these changes are preserved.
- Django: revision `fc7f42489ac3f353618f8d71e93dabe0c50b6dad` on `development`; its unrelated untracked ADR is untouched.
- After the full port, remove only the duplicated MetaTables SDK code on `mainsequence-sdk` branch `metatables_removal`. This branch does not change Django; production TS records and physical tables stay untouched.

## Path rule

- The final user-facing mapping is `mainsequence.meta_tables` and
  `mainsequence.client.metatables` public symbols to `metatables` root exports.
- The table maps the old SDK sources to their current client destinations. Deep module paths are internal and need not mirror the SDK.
- The public `metatables` root must additionally export the HTTP-facing classes so everyday users can replace imports without changing class or method calls.
- Shared platform behavior is imported from the `mainsequence` SDK on its `metatables_removal` working branch. This is a one-way dependency; the new distribution owns only MetaTables-specific behavior.
- The service catalog Alembic history lives at `api/backend/migrations/`; client Alembic helpers live at `src/metatables/migrations/`.

The [public interface inventory](public_interface_inventory.md) records 45 SDK-root names, 63 HTTP-client names, and 84 declared public HTTP model methods from the source revision.

## Source-file inventory

| SDK source | New-project destination | State | Direct SDK imports |
| --- | --- | --- | --- |
| `mainsequence/meta_tables/__init__.py` | `src/metatables/__init__.py` | lazy export merge; integration pending | mainsequence.instrumentation |
| `mainsequence/meta_tables/__main__.py` | Omitted: the source file was empty | no public interface | — |
| `mainsequence/meta_tables/compiled_sql/__init__.py` | `src/metatables/compiled_sql/__init__.py` | structural copy; integration pending | — |
| `mainsequence/meta_tables/compiled_sql/v1.py` | `src/metatables/compiled_sql/v1.py` | structural copy; integration pending | mainsequence.client.dtype_codec, mainsequence.client.metatables |
| `mainsequence/meta_tables/future_registry.py` | `src/metatables/future_registry.py` | copied | — |
| `mainsequence/meta_tables/hashing.py` | `src/metatables/hashing.py` | copied | mainsequence.meta_tables.pydantic_metadata, mainsequence.meta_tables.time_index_table_updates.configuration |
| `mainsequence/meta_tables/migrations/__init__.py` | `src/metatables/migrations/__init__.py` | structural copy; integration pending | mainsequence.client.exceptions, mainsequence.client.metatables, mainsequence.client.metatables.core, mainsequence.meta_tables.sqlalchemy_contracts |
| `mainsequence/meta_tables/migrations/alembic.py` | `src/metatables/migrations/alembic.py` | structural copy; integration pending | mainsequence.meta_tables.migrations, mainsequence.meta_tables.sqlalchemy_contracts |
| `mainsequence/meta_tables/migrations/env.py` | `src/metatables/migrations/env.py` | structural copy; integration pending | mainsequence.meta_tables.migrations |
| `mainsequence/meta_tables/migrations/provider.py` | `src/metatables/migrations/provider.py` | structural copy; integration pending | mainsequence.meta_tables.migrations |
| `mainsequence/meta_tables/migrations/registry.py` | `src/metatables/migrations/registry.py` | structural copy; integration pending | mainsequence.meta_tables.sqlalchemy_contracts |
| `mainsequence/meta_tables/migrations/scaffold.py` | `src/metatables/migrations/scaffold.py` | structural copy; integration pending | — |
| `mainsequence/meta_tables/migrations/templates/__init__.py` | `src/metatables/migrations/templates/__init__.py` | structural copy; integration pending | — |
| `mainsequence/meta_tables/migrations/templates/env.py.mako` | `src/metatables/migrations/templates/env.py.mako` | structural copy; integration pending | — |
| `mainsequence/meta_tables/migrations/templates/script.py.mako` | `src/metatables/migrations/templates/script.py.mako` | structural copy; integration pending | — |
| `mainsequence/meta_tables/pydantic_metadata.py` | `src/metatables/pydantic_metadata.py` | copied | — |
| `mainsequence/meta_tables/schema_names.py` | `src/metatables/schema_names.py` | copied | — |
| `mainsequence/meta_tables/sqlalchemy_contracts.py` | `src/metatables/sqlalchemy_contracts.py` | structural copy; integration pending | mainsequence.client.dtype_codec, mainsequence.client.metatables |
| `mainsequence/meta_tables/time_index_table_refs.py` | `src/metatables/time_index_table_refs.py` | structural copy; integration pending | mainsequence.client.dtype_codec, mainsequence.client.metatables, mainsequence.client.utils, mainsequence.code_repository_context, mainsequence.logconf |
| `mainsequence/meta_tables/time_index_table_updates/__init__.py` | `src/metatables/updaters/__init__.py` | structural copy; integration pending | — |
| `mainsequence/meta_tables/time_index_table_updates/configuration.py` | `src/metatables/updaters/configuration.py` | structural copy; integration pending | mainsequence.client, mainsequence.client.models_helpers, mainsequence.meta_tables.pydantic_metadata, mainsequence.meta_tables.sqlalchemy_contracts, mainsequence.meta_tables.time_index_table_refs |
| `mainsequence/meta_tables/time_index_table_updates/dependencies.py` | `src/metatables/updaters/dependencies.py` | structural copy; integration pending | mainsequence.meta_tables.time_index_table_refs |
| `mainsequence/meta_tables/time_index_table_updates/managers.py` | `src/metatables/updaters/managers.py` | structural copy; integration pending | mainsequence.client.data_sources_interfaces, mainsequence.client.dtype_codec, mainsequence.client.metatables, mainsequence.instrumentation, mainsequence.logconf, mainsequence.meta_tables |
| `mainsequence/meta_tables/time_index_table_updates/namespacing.py` | `src/metatables/updaters/namespacing.py` | structural copy; integration pending | — |
| `mainsequence/meta_tables/time_index_table_updates/runner.py` | `src/metatables/updaters/runner.py` | structural copy; integration pending | mainsequence.client, mainsequence.client.dtype_codec, mainsequence.instrumentation |
| `mainsequence/meta_tables/time_index_table_updates/updaters.py` | `src/metatables/updaters/updaters.py` | structural copy; integration pending | mainsequence.client.metatables, mainsequence.code_repository_context, mainsequence.instrumentation, mainsequence.logconf, mainsequence.meta_tables, mainsequence.meta_tables.time_index_table_refs |
| `mainsequence/meta_tables/time_index_table_updates/utils.py` | `src/metatables/updaters/utils.py` | structural copy; integration pending | — |
| `mainsequence/client/metatables/__init__.py` | Folded into `src/metatables/__init__.py` | public lazy exports | — |
| `mainsequence/client/metatables/core.py` | `src/metatables/models.py` | structural copy; integration pending | mainsequence.code_repository_context, mainsequence.logconf, mainsequence.meta_tables.time_index_table_updates.configuration |

Inventory: all 29 SDK Python/template sources are accounted for. The empty launcher was omitted and the nested HTTP initializer was folded into the public facade. The SDK-extracted implementation is directly under `src/metatables/`; its root combines 45 SDK-root and 63 HTTP-client names through lazy exports. Shared-helper behavior, transport, and interface verification remain pending; source coverage is not interface parity.

## Dependency closure and compatibility work

- The new package imports SDK-owned authentication, generic transport, model bases, exceptions, value sets, repository context, instrumentation, and logging from `mainsequence`. It retains local MetaTables dtype and DataSource interfaces. The SDK branch is a runtime dependency while this client is ported.
- Inventory and preserve package `__all__`, lazy exports, module attribute forwarding, class/method signatures, Pydantic aliases, exceptions, data transformations, optional local-data support, and updater/migration behavior.
- Dynamic model paths, Alembic template imports, and `importlib.resources` package names were rewritten for the new distribution; behavior remains unverified. Existing legacy generated code and CLI calls continue using the old SDK during Stage 2.
- The relocated MetaTables files use `metatables` package paths for TS modules and SDK paths for shared platform modules. Root exports are lazy. Their runtime behavior and the final HTTP transport remain unverified.
- The initial Stage 2 copy was not tested. The subsequent test stage now resolves all 108 public root exports from a locally built wheel and passes the available in-process suite; the client-to-service exit gate remains red.

The [SDK removal consumer inventory](sdk_removal_consumer_inventory.md) records seven shared-client/CLI files and 18 test files outside the mirrored trees that reference old TS surfaces. The SDK branch now contains the extraction ADR; its MetaTables implementation remains until the new package works.

## Shared-helper ownership checkpoint

The initial mirror copied 20 SDK support modules. Fifteen generic platform files
were removed from this project: defaults, runtime flags, repository identity
security, logging, CodeRepository context, instrumentation, generic client base,
exceptions, authentication/request utilities, value sets, platform model helpers,
observability, User models, and Foundry models. The MetaTables source now imports
those capabilities from `mainsequence`. Five MetaTables-specific support files
remain local: the dtype codec and four local DataSource interface files.

`pyproject.toml` temporarily sources `mainsequence` from its
`metatables_removal` branch. The dependency must be replaced with a released SDK
version before publishing the independent distribution. This correction did not complete the client route/auth mapping. The
subsequent test stage ran the available suite and recorded its remaining gaps
in the [Phase 1–3 test plan](../testing/phase123_test_plan.md).

The [HTTP operation map](http_operation_map.md) records 39 explicit model call sites. The client-to-service gate currently reports 25 gaps: 23 unmapped service calls plus inherited CRUD and broader method-behavior review. This does not yet establish complete wire compatibility.

## Current HTTP boundary

The mirrored Python models retain their old method names and payload classes, but their
new-service route and authentication mapping is still open while the Stage 1 API is
incomplete. The copied SDK base class originally defaults to Django `/api/v1/`. The
MetaTable, TimeIndex, update, detail, run, and column models resolve
`METATABLES_API_URL` at call time and fail before sending a request when it is
not configured; platform
DataSource and CodeRepository reads remain separate Django integration work. Do not
publish or use this copy as a functional client yet. The test stage verified one
client-to-service operation over loopback HTTP, the Django-owned DataSource call
shape, 108 public root exports, and the URL mappings. The remaining operation
coverage gate is red; see the [test plan](../testing/phase123_test_plan.md).

## Remaining local support files

| SDK source at the extraction baseline | New-project destination | Owner |
| --- | --- | --- |
| `mainsequence/client/dtype_codec.py` | `src/metatables/dtype_codec.py` | MetaTables |
| `mainsequence/client/data_sources_interfaces/__init__.py` | `src/metatables/local_data/__init__.py` | MetaTables |
| `mainsequence/client/data_sources_interfaces/duckdb.py` | `src/metatables/local_data/duckdb.py` | MetaTables |
| `mainsequence/client/data_sources_interfaces/sqlite.py` | `src/metatables/local_data/sqlite.py` | MetaTables |
| `mainsequence/client/data_sources_interfaces/local_paths.py` | `src/metatables/local_data/local_paths.py` | MetaTables |

The SDK remains the owner of generic support files. MetaTables-specific branch
DataSource resolution and the updater tracer handle now live in this package;
see [SDK dependency resolution](sdk_dependency_resolution.md).

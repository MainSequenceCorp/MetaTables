# MetaTables documentation

This repository will own the MetaTable catalog, time-index tables, updates,
permissions, search, and the FastAPI projection. Documentation is grouped by
concept and changes with the implementation. The Django TS Manager remains the
serving implementation during Stage 1; pages here distinguish ported behavior
from intended behavior.

## Current implementation

- [Time-index storage layout](time_index_tables/storage_layout.md) describes the
  first ported, API-independent contract and its testable validation rules.
- [Time-index table catalog](time_index_tables/README.md) distinguishes stored
  metadata from the physical operations still to port.
- [Time-index table updates](time_index_table_updates/README.md) covers update
  identity, dependency edges, and the concurrency limit.
- [MetaTable concept](metatables/README.md) records the catalog identity and
  state axes that subsequent work must implement.
- [MetaTable schema graph](metatables/schema_graph.md) describes the
  visibility-filtered internal foreign-key traversal.
- [Relational table contract](metatables/table_contract.md) documents the
  ported neutral payload validation and its remaining integration boundary.
- [Namespaces](namespaces/README.md) describes normalization, Environment
  scope, and the implemented internal grant propagation.
- [Labels and search](search/README.md) records the implemented local
  label catalog and the search behavior still to port.
- [Authorization boundary](permissions/README.md) records the agreed ownership
  split and the current implementation boundary.
- [Inbound caller proof](permissions/caller_assertions.md) documents the
  ADR-0046 verifier, trust configuration, and failure behavior.
- [Python package boundary ADR](adr/0001-python-package-boundary.md) records the
  public import path and its separation from the FastAPI transport.
- [Client/API code ownership ADR and relocation plan](adr/0006-client-api-code-ownership.md)
  places all SDK-extracted client code in `src/` and all service code in `api/`.
- [SDK extraction dependency resolution](python_package/sdk_dependency_resolution.md)
  records the MetaTables-owned DataSource and tracer adapters.
- [Stage 2 SDK mirror manifest](python_package/mirror_manifest.md) maps both
  SDK source trees to the new package and tracks copied versus pending files.
- [Stage 2 public Python interface inventory](python_package/public_interface_inventory.md)
  lists the source exports and declared HTTP model methods to preserve.
- [Stage 2 HTTP operation map](python_package/http_operation_map.md)
  identifies copied client action calls that still need new-service API mappings.
- [SDK removal consumer inventory](python_package/sdk_removal_consumer_inventory.md)
  records CLI and shared-client references on `metatables_removal` to update after porting.
- [Independent catalog ADR](adr/0002-independent-catalog.md) records the
  PostgreSQL ownership and migration boundary.
- [Local MetaTable grants ADR](adr/0003-local-metatable-grants.md) records the
  first application-owned User/Team object-grant predicate.
- [Local actor membership ADR](adr/0008-local-actor-membership.md) records
  application-owned Organization and Team authorization facts.
- [Namespace grant propagation ADR](adr/0004-namespace-grant-propagation.md)
  records the additive copied-grant behavior.
- [Local labels ADR](adr/0005-local-label-catalog.md) records UID-based
  Organization labels and local table/update links.

## Historical source inventory

These Django paths are the source for the Stage 1 parity review. The concept
pages above describe the new owner's current implementation and remaining work.

| Concept | Django source at the recorded baseline |
| --- | --- |
| MetaTables and physical operations | [MetaTable service](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/meta_table_services.py) |
| Time-index tables and update nodes | [Time-index models](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/time_index_tables.py) |
| Namespaces | [Namespace service](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/namespace_services.py) |
| Labels and search | [Search index](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/search_index.py) and [refresh flow](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/search_index_refresh.py) |
| HTTP actions | [TS Manager routes](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/urls.py) |

## Test and adoption gate

- [Phase 1–3 verification plan](testing/phase123_test_plan.md) maps the public client, service, catalog, physical operations, and deployed adoption evidence to tests and explicit exit criteria.
- [Django behavior baseline](testing/django_behavior_baseline.md) records scoped source-test evidence and the current MetaTable filter contract before porting.

## Migration and API inventory

- [Local library runtime guide](operations/local_runtime.md) covers installation,
  SDK login, catalog configuration, standalone service startup, Python client
  examples, optional physical DataSources, and troubleshooting.
- [Stage 1 baseline](operations/phase1-baseline.md) records source revisions,
  destructive-data limits, and the current implementation checkpoint.
- [Catalog operations](operations/catalog.md) describes independent migrations,
  deployment configuration, and the physical-data boundary.
- [PostgreSQL table creation](operations/postgresql_table_creation.md) describes the
  first internal DDL adapter, its transaction outcome, and its remaining use-case boundary.
- [PostgreSQL data snapshot](operations/postgresql_snapshot.md) documents the
  bounded read of an authorized catalog table.
- [PostgreSQL introspection](operations/postgresql_introspection.md) documents
  physical shape refresh and catalog binding revalidation.
- [PostgreSQL time-index tail reads](time_index_tables/time_index_tail.md)
  documents the first bounded physical read of time-index observations.
- [Migration credentials](operations/migration_credentials.md) describes the
  internal short-lived PostgreSQL role issuer and its remaining API/client boundary.
- [Django integration boundary](integrations/README.md) lists external UID
  references and the authentication/DNS stop point.
- The running API exposes its current route schema at `GET /openapi.json`;
  local mode serves it through the Vite proxy at `/api/openapi.json`.
- [Contract validation API](api/contract_validation.md) specifies the first
  signed-caller FastAPI operation and its independent response shape.
- [Time-index update constants API](api/update_constants.md) records the
  signed-caller projection of the current updater state codes.

The import package is `metatables`, installed from `src/metatables`.
`api/` is the FastAPI transport layer. Stage 2 has begun mirroring the SDK
client into this package while Stage 1 service work continues. The existing
SDK and Django TS API remain available during this parallel stage.

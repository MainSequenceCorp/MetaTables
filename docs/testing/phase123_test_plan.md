# Phase 1–3 verification plan

Status: execution in progress. A green subset is not the Phase 1–3 exit gate.

## Purpose and current baseline

This repository owns both the `metatables` Python client and the FastAPI service. Tests must exercise the public client against the real service routes and the independent catalog, in addition to testing domain code in isolation. The service's `GET /openapi.json` records the current implemented surface; the client operation inventory records 39 explicit HTTP call sites plus inherited CRUD behavior. Thus authentication is not the only remaining work. The suite will record missing routes and client transport as failures in the final coverage gate, never as successful tests or silently skipped behavior.

The suite is scoped to this repository's independent catalog. It does not migrate or erase Django TS records or physical table contents. Any test that performs DDL uses a dedicated disposable DataSource database and generated schema/table names. No test uses the development Django catalog as a fixture.

## Test identity and dependency boundaries

- Business-operation tests override only FastAPI's `authenticated_caller` dependency with a fixed `AuthenticatedCaller` in the test app. This bypass is installed through `app.dependency_overrides` in fixtures, cleared after each test, and cannot be enabled by runtime configuration or a production route.
- A separate caller-proof suite exercises the real signed-assertion verifier: missing, forged, wrong release/Environment, expired, key rotation, and public-key outage. No bypass is used there.
- DataSource test doubles reproduce only their documented connection responses and failure states. The application evaluates its own User/Team grants and operation rules from its own permission state.
- API tests use isolated catalog sessions. Physical tests use a separate, disposable PostgreSQL database and explicit DataSource capabilities. Deployed TLS and gateway identity require a release environment and are a distinct gate.
- Client-to-service tests send the real public client method through its configured transport into the ASGI app. Direct `TestClient` calls alone do not prove the public Python interface works.

## Coverage matrix

| Gate | Required evidence | Test layer | Current state |
| --- | --- | --- | --- |
| Package | Clean wheel and sdist contain `api`, `metatables`, both Alembic histories and templates; public exports and CLI import without legacy TS packages | installed-package smoke | Wheel and sdist built; 108 wheel exports load, assets present; clean dependency installation outstanding |
| API schema | Every intended client operation has a route, method, request/response schema, error mapping, and an operation-to-client ledger entry | OpenAPI and ledger check | Twenty-one operations mounted; majority unmapped |
| Catalog | Fresh migration, registration, state transitions, UID uniqueness, namespaces, updates/dependencies, labels, grants, protection, deletion rules | repository + API | Internal slices tested previously; HTTP coverage absent |
| Identity and permissions | Real caller-proof negative cases; isolated bypass fixture for business tests; application-owned actor and Team membership, revocation, scope, list/search/bulk/graph filtering | auth + API + local catalog | Proof verifier and local member/Team records exist; one protected API route uses them; business admission remains incomplete |
| DataSource and physical | Release grant/capability filtering, credential redaction, PostgreSQL/Timescale DDL, introspection, snapshots, writes, migration role, TLS and errors | API + disposable physical DB + deployed check | Internal adapters partial; deployed checks outstanding |
| MetaTables client | All 39 explicit HTTP call sites, inherited CRUD methods, 63 HTTP exports and 45 original root exports preserve public signatures, return shapes, aliases and exceptions | public client → ASGI API | Collection contract over loopback; detail contract, body filter, schema graph, introspection, update registration and graph mutations, details patches, historical run creation, execution start/finish, and stored statistics read/write through ASGI; full response/source-file parity and 25 coverage gaps remain |
| Time index and updaters | Table indexing, update graph, run lifecycle, statistics, progress, dependency ordering, updater manager/runner behavior, idempotency, replay | client → API + isolated DB | Server state and client code partial; no end-to-end path |
| Client Alembic and CLI | Provider discovery, registry, generated templates/imports, migration role use, upgrades, CLI commands, installed wheel assets | public client + CLI + physical DB | Structure ported; behavior unverified |
| Search/labels/graph | Label CRUD, document refresh, search rankings and permission filtering, table/update dependency graph | API + catalog | Internal labels/graph slices only |
| Operational failures | Django outage, DataSource outage, unknown DDL outcome, retries, reconciliation, concurrent operations, pagination bounds and error bodies | API + physical DB | Some internal tests; no full API path |
| External adoption | Vite, agents, Pod Manager, SDK removal branch, live gateway/Django/TLS, coexistence and old UID routing | cross-project/deployed | Cannot be proven by this repository's in-process suite alone |

## Execution order

1. **Inventory and baseline.** Record the exact code revision, current routes, client methods, existing tests, environment dependencies, and baseline test results. Add a machine-checkable client-to-route ledger. An unassigned operation is a gap.
2. **Test harness.** Create shared fixtures for the isolated catalog, caller dependency override, local permission state, fake DataSource connection responses, ASGI transport for the public client, and optional physical PostgreSQL. Keep the bypass in `tests/` only.
3. **Existing route vertical slices.** Exercise the real public client through the service for contract validation; exercise the constants route through API. Check normalized result, errors, identity scope, and no accidental Django TS traffic.
4. **Catalog and permission vertical slices.** Expose and test the missing server operations one concept at a time: MetaTable registration/management; table and time-index reads/writes; updates; namespace/grants; labels/search/graph; schema migration roles. Every operation must pass service-unit, API, and public-client cases where a public method exists.
5. **Physical and migration slices.** Run fresh Alembic migrations on a disposable independent catalog, use a separate disposable PostgreSQL DataSource, verify DDL/rollback/unknown-outcome handling, compiled SQL, migration role, client Alembic generation, and updater execution.
6. **Package and compatibility.** Build and install wheel in a fresh environment with the selected SDK version. Compare root symbols, public signatures, Pydantic aliases, exceptions, and method results with the source inventory. Verify no `metatables` server import cycle and no old TS URL fallback.
7. **External gate.** Verify a deployed release with real gateway assertion, application-owned permissions, DataSource grant, TLS variants, Vite/agent/Pod Manager consumers, old/new catalog routing, and rollback rehearsal. These require their own environments and cannot be replaced by an auth bypass.

## Exit criteria

- All tests in the repository suite pass in the declared environment. Focused unit tests, ASGI client-to-service tests, two-database physical integration tests, migration/packaging tests, and compatibility tests all run. Any unavailable external gate is reported as **not verified**, not passed.
- Each current and intended public client HTTP method is linked to a tested service operation, or an owner-approved interface change is documented. The final ledger has no `unmapped`, `candidate`, `xfail`, or `skip` entries for required functionality.
- Stage 1 and Stage 2 task checklists are reviewed against evidence, not only test counts. Stage 3 additionally requires deployed gateway, DataSource/TLS, and cross-project adoption evidence before it can be finalized.
- Do not mark Phase 1, 2, or 3 complete while the client transport is unconfigured, server routes are missing, the SDK import transition is unresolved, or Vite/agent/Pod Manager adoption remains unverified.

## Commands and safety

Use the project's `.venv` for the in-process suite. Scope exploratory runs to new or affected test modules; run the complete project suite only at the final gate. Physical tests require explicit disposable database URLs and refuse the Django database or an existing user schema. Run migrations against a disposable catalog URL. Record command, revision, and result in this page after each gate.

From the project root, the phase gate is `.venv/bin/python -m pytest -q -p no:cacheprovider` with `METATABLES_TEST_CATALOG_URL` and `METATABLES_TEST_PHYSICAL_URL` set to separate dedicated test databases. The client ledger can be inspected directly with `.venv/bin/python scripts/check_client_api_coverage.py`. Package checks use `uv build --wheel --sdist --offline` followed by `.venv/bin/python scripts/check_distribution_sources.py`; the latter rejects deleted API or client modules left in generated build output. The loopback transport test requires permission to bind `127.0.0.1`; a sandbox denial is an environment failure and must not be counted as a product pass or an approved skip.

## Execution log

- 2026-09-27: plan written from the route and client inventory.
- Baseline, with physical database URLs explicitly unset: `88 passed, 3 skipped`. The skipped tests need two disposable PostgreSQL databases.
- Added an in-process public `MetaTable.validate_contract` → FastAPI test, a test-scoped caller override, SDK DataSource resolver tests, all-root-export import check, no-legacy-fallback check, and CLI smoke check. Focused E2E suite: `12 passed`. Full in-process repository suite: `100 passed, 3 skipped`. The test bridge replaces network transport and does not verify release credentials.
- `uv build --wheel` and `uv build --sdist` succeeded. Importing the wheel from `/tmp` resolved all 108 root exports; both archives contain the client Alembic templates and service catalog revisions. A clean dependency installation and runtime migration from the built distribution remain unverified.
- The public client reached FastAPI through the actual SDK request function and a loopback Uvicorn server, with only the test actor dependency and session credentials bypassed. Separate tests verify the Django-owned DataSource request path/payload and the branch resolver's actual SDK `get_by_uid` lookup; endpoint mappings removed from the SDK branch are now owned by the extracted client.
- A checked-in signature baseline from `mainsequence-sdk@a91d171` confirms all 84 declared public HTTP model methods retain their parameter and return annotations after extraction. It does not verify their behavior or clear the method-parity exit requirement.
- `METATABLES_API_URL` now selects the FastAPI release origin at call time. The loopback client test uses this normal configuration path and the built wheel resolves the same table/update routes from a separate directory. SDK authentication remains the owner of the HTTP bearer session; deployed gateway authentication is unverified.
- `scripts/check_client_api_coverage.py` exits nonzero with **39 gaps**: 37 service calls lack a tested route mapping, plus inherited CRUD review and 84-method behavior review. The Django-owned DataSource call and `MetaTable.validate_contract` are mapped. The check is now a failing pytest phase-exit test, so the complete suite is **121 passed, 1 failed, no skips**. The failure is the missing-operation gate, not a passing functionality claim.
- Applied `0007_backend_reservation` to the named local test catalog. The guarded physical slice passed `7/7`; post-test checks found zero catalog MetaTables, zero journal rows, and zero test schemas. This does not replace deployed PostgreSQL/Timescale/TLS verification.
- Withdrawn checkpoint: Django issue #639 temporarily added `GET /api/v1/users/runtime-actor/`; its focused eight-test suite passed. The new app temporarily used an outbound directory client and cache; its focused tests passed `15/15`. The owner then rejected this boundary. These components and tests have been removed and their results are not evidence for the accepted design.
- Withdrawn checkpoint: the former `MetaTable.validate_existing_contract` detail route used the directory dependency; its focused two-test slice passed. The old full suite was **134 passed, 1 failed** with 38 gaps. That route was removed and later rebuilt against application-owned membership. This count is historical, not the current gate result.
- The owner clarified that Django's role is caller authentication only. Django ADR 014 and issue #639 were withdrawn, and the runtime actor directory endpoint and client were removed. The detail validator above was also removed because its authorization source depended on that rejected design. The gate returned to **39 gaps** at that checkpoint; earlier counts are historical execution checkpoints.
- ADR 0008 now owns local Organization and Team membership. Alembic revision 0008, the local actor resolver, and a client-to-ASGI detail-contract test replace the withdrawn directory dependency. The focused membership, client, and migration suite passed **4 tests**. The ledger now maps the detail action again; full-suite and deployed results still need fresh evidence.
- Fresh guarded full suite against dedicated `metatables_stage1` and `metatables_stage1_physical` databases: **120 passed, 1 failed**. The single failure is the deliberate client-to-service gate, currently **38 gaps** (36 unmapped service calls, inherited CRUD review, and 84-method behavior review). No membership or migration test failed. This is not a Stage 1–3 pass.
- The local test catalog was upgraded to `0008_local_actor_membership`; its three membership tables and version were verified. The new schema-graph client-to-ASGI route passed its focused test, including depth clamping and Team-membership revocation. The latest ledger check now reports **37 gaps** (35 unmapped service calls plus the two broad reviews). The full-suite result above predates this graph route.
- Fresh guarded full suite after the graph route: **124 passed, 1 failed**. The remaining failure is the deliberate 37-gap client-to-service coverage gate. No other test failed; deployed and consumer adoption gates remain unverified.
- Packaging inspection found that setuptools' ignored `build/lib` directory retained the withdrawn `django_directory.py` module and included it in a wheel despite its removal from source. The stale generated file was deleted, the wheel and sdist rebuilt offline, and both archives now contain revision 0008 and the graph route with no deleted module. `scripts/check_distribution_sources.py` compares API and client Python modules against source after future builds.
- The next `MetaTable.filter_by_body` slice was inventoried against Django's request serializer and queryset. Its alias filters, ordering, label semantics, permission-before-count behavior, and nested table/DataSource response are wider than the current internal query. It remains unmapped in the ledger until the public client receives fully hydrated matching objects through the service.
- `MetaTable.filter_by_body` now reaches `POST /meta-tables/filter/` through the public client. A focused ASGI test covers visible rows, count-before-page, Environment scope, and immediate grant revocation. The route projects catalog-owned nested fields, but has no current nested DataSource summary or Environment display name; its phase-exit ledger row remains unmapped. The operation count is now 18 and the gate still reports 25 gaps.
- `TimeIndexTableUpdate.get_or_create` now reaches `POST /time-index-table-updates/get-or-create/` through the public client. Its test covers first creation, idempotent repeat, stored branch UID, and edit-grant revocation. Source-code file storage and full details/label response hydration remain open; its ledger row remains unmapped. The operation count is now 19 and the gate still reports 25 gaps.
- `MetaTable.patch` now reaches `PATCH /meta-tables/{table_uid}/` for identifier, Namespace, description, labels, and deletion protection. Its public-client test covers the stored changes and edit-grant revocation. Contract replacement and full response hydration remain open; its ledger row remains unmapped. The operation count is now 20 and the gate still reports 25 gaps.
- Removed the unapproved local administrator role, mutation routes, and revision 0009. The named disposable `metatables_stage1` catalog was restored to revision 0008 after checking its database name, starting revision, and absence of administrator rows. Focused membership, grant, migration, and client tests passed **11/11**. No administrator semantics have been accepted.
- A protected catalog query that encounters a database connection failure now returns a generic 503 without leaking SQL or credential text. Its focused outage and adjacent caller/client tests passed **15/15**. The wheel and sdist were rebuilt and matched current source modules.
- The internal MetaTable body-filter query now supports the source action's exact/list/contains aliases, Namespace and local-label filters, time-index kind, text query, ordering, and visibility-before-count/page. Focused body-filter and existing query tests passed **4/4**. The client ledger remains red because the public route and full hydrated response are not implemented.
- The scoped Django source baseline passed **72/72** table API, Namespace, and search tests plus **213/213** Environment isolation, update, import, and query/statistics tests using `--keepdb --noinput`. [The behavior record](django_behavior_baseline.md) distinguishes mock-backed contracts from test-database evidence. No existing physical table or production DataSource was used.
- The internal update repository now mirrors Django's clear-dependencies state transition without exposing a route: both edge kinds and the cached linkage/priority are reset atomically, and a second call returns zero removed edges. Focused catalog and body-filter tests passed **20/20**.
- Deployed gateway, Django DataSource grant/TLS, Vite, agent, Pod Manager, and old/new catalog coexistence evidence is still outstanding. No Phase 1, 2, or 3 completion is claimed.
## Update dependency priority client operation

The public client graph, dependency mutations, details patches, historical run
creation, execution start/finish, and stored statistics read/write are mapped in the
operation ledger and
verified by `tests/e2e/test_update_dependency_priority_client_api.py`. Its
in-process HTTP test proves that hidden updates are absent, a hidden graph node
cuts traversal, grant changes affect the next request, and the public method
receives a DataFrame with canonical update UIDs. It also verifies that the
mutations require edit grants on the affected output tables, reject cycles,
and add or clear both edge kinds idempotently. The details patch and standalone
run creation return mirrored client models. The remaining client mapping
gate must still pass before Stage 3 is complete.

After both graph operations, the local full suite ran **138 passed, 3 skipped,
1 failed**. The only failure is the intentionally strict client operation
gate. The dependency operations passed their focused client/API and
catalog suite **19/19**; the later details route passed its focused client test.
The refreshed gate reports
25 gaps, comprising 23 unmapped service calls, inherited CRUD review, and
wider method behavior review. The three skipped integrations require an
explicit disposable PostgreSQL test database. The wheel and sdist were rebuilt
after dependency clear, and their Python modules match current source.

The execution finish slice exposed a catalog invariant missing from the
initial port: an arbitrary historical run of the same update could end the
active execution. Revision 0009 adds `execution_run_uid` to update details. The
focused client/API and catalog suite passed 19/19 with denial, wrong-run,
idempotence, and changed-result cases. The finish route returns the expected
top-level keys; exact nested Django serializer parity remains open.

The compressed statistics write passed a focused public-client/API test and two
merge-rule tests. It rejects malformed compressed payloads and requires the
output table edit grant. Physical refresh remains unported.

The MetaTable introspection client/API slice passed with a fake physical
adapter. It proves local grant denial before DataSource lookup, a saved
snapshot, and grant revocation. Real PostgreSQL introspection and deployed
release-grant checks remain separate physical gates.

The refreshed 17-operation OpenAPI inventory and strict client gate now report
25 gaps: 23 unmapped service calls plus inherited CRUD and method-behavior
reviews. The full local suite is **141 passed, 3 skipped, 1 failed**. The one
failure is the deliberate coverage gate. The wheel and sdist were rebuilt
offline and match current source modules. The three skipped physical tests
still need dedicated disposable PostgreSQL URLs.

The next three public-client slices added body filtering, update registration,
and MetaTable metadata patching. Each passed its focused client-to-ASGI test.
Adding the detail PATCH path initially caused the client's trailing-slash
contract-validation request to receive 405; the compatibility alias for that
path fixed the regression, and the affected focused suite passed 6/6. The
generated OpenAPI inventory now has **20 operations**. The latest complete
in-process run is **144 passed, 3 skipped, 1 failed**. The only failure is the
strict 25-gap client-operation gate: all three new ledger rows remain open for
the documented response/contract/source-file gaps. The wheel and sdist were
rebuilt offline after these changes, and their Python module inventories match
the current source. No deployed gateway, DataSource grant, or TLS evidence was
obtained in this run.

The public `MetaTable.column_search()` method now reaches a protected GET
route. Its focused client test searches a visible column, suppresses a hidden
matching table from results and count, and sees immediate revocation. Full
MetaTable nested response parity remains open, so the operation stays unmapped
in the strict phase ledger. The refreshed OpenAPI inventory has **21
operations**. The latest full in-process suite is **144 passed, 3 skipped,
1 failed**; its only failure is the 25-gap phase-exit coverage gate. The wheel
and sdist were rebuilt offline and their Python modules match source. The
three skipped physical tests still require disposable PostgreSQL URLs.

The named local `metatables_stage1` and `metatables_stage1_physical` databases
were then supplied to the guarded tests. The three physical integrations
passed **7/7** with the libpq-compatible URL. The full suite with those URLs
is **147 passed, 1 failed, 0 skipped**; the only failure remains the explicit
25-gap client coverage gate. An initial malformed driver-prefixed test URL
caused a setup failure and left one synthetic catalog row, journal row, and
physical test schema. Those exact synthetic objects were removed. Post-cleanup
queries confirmed zero MetaTable rows, zero physical-operation rows, catalog
revision `0009_execution_run_identity`, and zero matching physical test
schemas. No existing physical table or row was changed.

- 2026-09-27: Added six public-client mappings: physical last-index statistics refresh, atomic update-state batch, last observation, both date-range reads, and suffix deletion. Four focused client-to-ASGI tests passed. A guarded physical test in the dedicated local `metatables_stage1_physical` database passed for paged reads, latest-per-coordinate reads, suffix deletion, and rebuilt statistics using one synthetic schema that was removed. The generated FastAPI inventory now has 27 operations and the strict client ledger reports 19 remaining gaps. Deployed DataSource grants/TLS and catalog-commit reconciliation after a physical deletion remain unverified.

- 2026-09-27: Added the public chunked DataFrame upload mapping. Its focused client-to-ASGI test passed for two chunks and edit-grant revocation. The guarded physical test passed for overwrite, coordinate preservation, and rebuilt statistics in a synthetic schema removed after the test. This lowers the strict client ledger to 18 gaps. Catalog reconciliation after a committed physical write remains open.

- 2026-09-27: Added ordinary public MetaTable deletion with the existing operation journal. The client-to-ASGI tests passed for grant denial, successful physical/catalog deletion, definite physical failure, and retry. The guarded physical test passed for restrictive PostgreSQL DROP in a disposable schema. The strict client ledger is now 17 gaps. Cascade deletion and protection override semantics remain open.

- 2026-09-27: Added a managed-finalization route and public-client test for a reserved Alembic table, physical shape reconciliation, and grant revocation. This remains an open ledger row because batch failure isolation, time-index promotion, and post-finalization search refresh are not yet complete.

## Current client mapping checkpoint (2026-09-27)

The mirrored client now reaches FastAPI for chunked update DataFrame upload and
ordinary MetaTable deletion. Managed finalization reaches FastAPI and handles
physical contract reconciliation, including default-schema foreign keys and
the Alembic version root, but is still partial. The catalog-only registration
core is implemented and tested; its public route awaits the local creation
permission rule. The strict coverage gate reports **17 gaps across 39 explicit
call sites**. A scoped suite run produced **152 passed, 4 skipped, 2 failed**:
the expected coverage gate and a loopback bind denied by the sandbox. The
loopback test passed when run with network permission; its failure was not an
application defect. After the catalog-registration tests were added, the full
suite with loopback permission and only the intentional coverage gate excluded
passed **157 tests, 4 skipped**. Focused catalog-registration tests passed
(2 tests), managed-finalization tests passed (3 tests), and ordinary-deletion
tests passed (3 tests). No phase-exit claim is made
while the gate is red.

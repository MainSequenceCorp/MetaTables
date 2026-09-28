# ADR 0007: Local mode at the MetaTables runtime trust boundary

Date: 2026-09-27

Status: Accepted 2026-09-27, amended to use the application-owned actor
membership established by ADR 0008.

## Context

An independent Vite MetaTables admin site needs to call this FastAPI service
while both run locally. Today, a browser cannot supply the
`X-MainSequence-Caller-Assertion` signed by the Main Sequence gateway.
`authenticated_caller` verifies that assertion against Django's public keys,
release UID, and Environment UID. The MetaTables catalog then resolves the
asserted User's current Organization membership and active Teams under ADR
0008. Local development can resolve the developer's User, Organization, and
Environment identity once through an authenticated Main Sequence SDK session
at startup. It does not need a gateway assertion on each request.

The existing `POST /meta-tables/validate-contract` and
`GET /time-index-table-update-constants` routes require the caller dependency.
The existing `POST /meta-tables/{table_uid}/validate-contract/` route also
requires actor facts and a local object grant. Most tables, update, namespace,
and detail data routes needed by the Vite site are not mounted yet. This ADR
does not assert that local mode or those routes already work.

The application's own object grant predicate consumes `TrustedActorFacts`: a
User UID, Organization UID, Environment UID, active status, and active Team
UIDs. It checks the local MetaTables catalog for scoped direct and inherited
grants. A local runtime must exercise those same checks. It must not create a
second route set, grant evaluator, development-only `allow all` rule, or manually
maintained actor identity file.

## Decision

Add an **explicit startup-selected `LOCAL_MODE`** to the FastAPI runtime. It
changes only how a request is admitted and where trusted actor facts come
from. Both modes then invoke the same route handlers, application operations,
catalog queries, and MetaTables authorization predicates.

```text
                               hosted                         local
request -> admit_request -> signed assertion             -> SDK-resolved actor
           actor_facts   -> catalog admission + Teams     -> SDK scope + catalog Teams
                         \_______________________________/
                                      |
                         same MetaTables grants, routes,
                         use cases, catalog and response
```

Select the mode once at process startup. An absent `LOCAL_MODE` means false;
the only accepted explicit values are `true` and `false`, with exactly `true`
enabling local mode. Any other value is a startup error. No request header,
query parameter, cookie, or Vite build variable can
select or change the mode. There is no fallback from an invalid hosted proof
or unavailable catalog to local identity.

### Common request contract

Refactor the FastAPI dependency boundary into two layers:

1. `admit_request` returns a typed, immutable caller context. In hosted mode,
   it preserves the current signed assertion verification and its existing
   401/503 outcomes. In local mode, it returns a context for the actor resolved
   at startup from the developer's authenticated SDK session. The local context
   contains **no fabricated signed assertion**.
2. `trusted_actor_facts` consumes that context. Hosted mode requires an
   Environment policy and active Organization membership under ADR 0008.
   Local mode uses the SDK-resolved Organization and Environment directly;
   no policy or membership seed is required or written. An existing policy
   must match the SDK Organization, and an explicitly inactive catalog member
   remains denied. Active Team memberships are read from the catalog on every
   protected request in both modes. No Django caller-directory client or
   workload token exchange participates in actor authorization.

The pure validation and constants routes depend on `admit_request`; they need
admission but no catalog lookup. Every route that reads or changes catalog
objects depends on `trusted_actor_facts` and calls the existing or future
operation-specific authorization check. This matches the current distinction
between the pure routes and the existing-contract route. Dependency providers
must be selected before constructing the hosted-only verifier; branching inside
a function with unconditional FastAPI `Depends(configured_verifier)` would still
try to construct it locally.

The `TrustedActorFacts` type and the SQL grant predicate stay mode-agnostic.
Neither a local actor flag nor `LOCAL_MODE` enters the permission predicate.
The SDK-resolved User still needs explicit object grants in the local catalog.
Local startup and admission do not create membership, policy, or grant records.

### Local actor and scope

When `LOCAL_MODE=true`, resolve the local actor once at startup using the
developer's authenticated Main Sequence SDK session. Obtain the User UID,
Organization UID, and active status from
`User.get_authenticated_user_details()`. Resolve the Environment UID from the
SDK's current registered CodeRepositoryBranch with
`resolve_organization_environment_uid()`. Validate canonical UIDs, the User's
Organization, and active status before admitting any request. Missing SDK
authentication, an unregistered branch, or an incomplete or inactive User
profile is a startup error, not a reason to invent identity facts. Active
MetaTables Team UIDs come only from the application catalog, not from the SDK.

Freeze the SDK identity for the lifetime of the process; changing Users or
branch Environment requires a restart. Catalog membership and Team status
remain live and affect the next protected request. The Organization and
Environment UIDs must match catalog rows and DataSource scope. Local mode has
no release UID: that value is needed for hosted assertion audience validation,
not for local MetaTables grants. Do not infer an actor from the workload
credential, an arbitrary `X-User-UID` header, or a browser-supplied Team list.
There is no `LOCAL_ACTOR_FILE` or manual identity configuration.

In local mode, reject a request carrying `X-MainSequence-Caller-Assertion`
instead of choosing between that header and the SDK-resolved actor. In hosted
mode, a local SDK session or local UID header has no authority; the signed
assertion remains mandatory. This avoids ambiguous precedence and prevents a
silently invalid proof from becoming a local actor.

### Local-only admission and browser access

This is a developer runtime with no per-browser identity. A holder of its
local development token can act as the SDK-resolved actor. This token is
a guard on access to a local debugging process, not a Main Sequence login or
a second source of User/Team identity. The Vite site does not sign assertions
or receive SDK credentials or the token. Consequently:

- Default to hosted mode. Require an explicit local runtime profile as well as
  `LOCAL_MODE=true`; absent or hosted profiles fail startup if local mode is
  requested. The local profile is a deployment setting, not a request value.
- The supported local launcher binds the API to `127.0.0.1` (or `::1`) only,
  for example port `8001`, and refuses `0.0.0.0` or a public interface.
  Reject non-loopback peers in local mode as defense in depth. Do not put this
  listener behind a public reverse proxy or tunnel; a reverse proxy on the
  same host can make remote requests appear local.
- Local service and clients share a random private token for the launch.
  The standalone CLI reads `METATABLES_LOCAL_TOKEN` from the environment;
  the optional browser launcher generates it and passes it
  privately to the Vite development proxy. Every local API operation requires
  `X-MetaTables-Local-Token`; compare it in constant time and return 401 when
  absent or wrong. Never log the token, embed it in browser JavaScript, or
  commit it to source control. The Vite proxy adds the header when forwarding
  site requests to the loopback API, sets `Host` to the API loopback host, and
  preserves the browser's `Origin`. The API checks `Host`. For POST, PUT,
  PATCH, and DELETE browser requests it requires an exact allowed `Origin`;
  an absent or foreign Origin is rejected. Native Python requests with no
  Origin or browser fetch metadata are admitted by the private token.
  Reject browser cross-site fetch metadata where
  present. Those checks are needed because CORS alone does not prevent a
  malicious page from submitting a simple request to a localhost service or
  its Vite proxy.
- Local catalog and physical DataSource configuration must point to disposable
  local resources. Do not ship the local profile with a hosted deployment. The
  hosted deployment should reject `LOCAL_MODE=true` even if it is accidentally
  present in environment configuration.
- Allow only explicit local Vite origins, initially `http://localhost:5175`
  and `http://127.0.0.1:5175` for `metatablesadmin`, in the local Origin check. If CORS is enabled,
  use that same exact list and the required methods and headers; never use a
  wildcard or treat CORS as authentication. The Vite development proxy keeps
  browser requests on its own origin and adds the private token. Pass the
  token to proxy configuration through a server-only environment variable,
  never a `VITE_` variable exposed to browser code. Direct browser calls to
  the local API are unsupported. The browser should use the same MetaTables
  API paths in both modes, with only its API base URL changing.

Implementation must define and enforce the local/hosted profile and listener
check in the runtime startup path, not just document a recommended command.
An ASGI app alone cannot prove that a local reverse proxy is not exposing a
loopback listener, so the supported deployment must also prohibit that setup.

The standalone library runtime is launched with `metatables serve --local`.
It prebinds the loopback socket, selects the local profile, resolves SDK identity,
and runs only the MetaTables API. `--migrate` applies the installed package's
catalog migrations. Python clients send the shared environment token only to
HTTP loopback endpoints, using a session isolated from platform SDK calls.

The optional browser development launch configuration belongs to `metatablesadmin`, in
`.vscode/launch.json`, and is named **MetaTables: API (8001) + Admin (5175)**.
Its admin-owned `scripts/dev.py` selects
`METATABLES_RUNTIME_PROFILE=local`, `LOCAL_MODE=true`,
`METATABLES_LOCAL_BIND_HOST=127.0.0.1`, and port 8001 by default. It generates
`METATABLES_LOCAL_TOKEN` and passes it only to the API and Vite server processes.
It prebinds a loopback listener, passes its file descriptor to Uvicorn, and the
API verifies that descriptor and address during startup. The API rejects local
mode under a hosted runtime-credential profile. The Vite
proxy sends `/api/*` to the loopback API and supplies the private token. The
browser sees neither token nor SDK credentials. No browser CORS access to the
API is enabled.

### Other Main Sequence integrations

`LOCAL_MODE` removes request-time Main Sequence **caller authentication**.
Startup still authenticates through the SDK to resolve the local User and
branch scope. The existing physical
DataSource integration uses `DjangoDataSourceClient`,
`MAINSEQUENCE_AUTH_MODE=runtime_credential`, and
`MAINSEQUENCE_RUNTIME_CREDENTIAL_*` to fetch a fresh connection snapshot and
release grant. Internal physical operations also use PostgreSQL. They have no
mounted HTTP routes yet.

For useful local physical-operation debugging without a release workload
credential, add a local DataSource provider at that integration boundary.
Select it once with the same local runtime profile; it returns the existing
`RuntimeDataSource` contract from an optional `LOCAL_DATA_SOURCES_FILE` whose
top-level JSON object contains `data_sources` as a list of runtime connection
snapshots. It validates source UID, Organization/Environment scope,
capabilities, status, and connection settings at startup. Local connections
must target loopback hosts; keep credentials out of source
control. When the file or source is absent, the physical operation returns an
unavailable outcome; it must **not** fall back to Django. The same use case,
capability checks, catalog grant checks, and physical adapter execute after
provider resolution. Hosted mode keeps the current Django provider and
release-grant semantics. SDK startup identity does not prove a Django release
grant, so local physical tests cannot replace hosted integration tests.

Other Django-backed integrations must be inventoried as new routes are added.
Their local provider must either be explicit at the integration boundary or
the operation must fail clearly as unavailable in local mode. Beyond the
documented SDK startup identity lookup, neither outcome may silently make a
Main Sequence authenticated call.

## Local development flow after implementation

1. Authenticate the Main Sequence SDK locally and use a registered
   CodeRepositoryBranch with a resolved Environment. Create and migrate a
   disposable local MetaTables catalog. The SDK supplies the actor scope
   directly; no separate membership or policy setup is required.
2. Configure `METATABLES_API_URL` and a generated `METATABLES_LOCAL_TOKEN`;
   run `metatables serve --local` on `127.0.0.1:8001`. The command
   resolves and freezes SDK actor facts at startup. Hosted assertions, JWKS,
   and workload credentials are not required for local requests.
3. Use the Python library against that API root. It includes the shared token
   only on loopback HTTP requests; native requests need no browser headers.
4. Configure a disposable local DataSource fixture only when debugging a
   physical operation. Otherwise, expect that operation to be unavailable.

See the [local runtime guide](../operations/local_runtime.md) for the complete
setup and launch procedure.

The currently mounted routes are insufficient for the proposed tables,
data-updates, and namespaces views. Building those routes is separate work;
each new protected route uses the same dependency and permission path in
both runtime modes.

## Verification

| Case | Expected result |
| --- | --- |
| `LOCAL_MODE` absent/false; valid assertion and catalog membership | Existing hosted identity, scope, and grant behavior. |
| Hosted mode; missing, forged, expired, or wrong-target assertion | 401; no local fallback, even if an SDK session exists. |
| Hosted mode; missing trust configuration or key-discovery outage | 503; no local fallback or stale public-key use. |
| Local mode; valid authenticated SDK User and branch scope, local profile, loopback listener, and local token | Pure and protected routes reach their normal handlers without JWKS or request-time SDK calls. |
| Local mode; SDK authentication unavailable, incomplete or inactive User, unresolved branch Environment, invalid profile, or public bind | Startup failure; no request is admitted. |
| Local mode; missing/wrong local token, assertion header, remote peer, wrong Host, or absent/foreign Origin on a browser write | Rejected; no precedence ambiguity or cross-site write. |
| Local mode; native Python client with a valid token and no browser headers | Same routes and grant checks as other admitted local requests. |
| Local mode; wrong Organization/Environment or absent table grant | Same deny/404 behavior as hosted facts fed to the same grant predicate. |
| Local mode; direct and Team grants on mounted protected routes | Same scoped results and decisions as hosted facts with identical UIDs. Future list/count/search/detail/edit routes need their own verification before mounting. |
| Local mode; allowed Vite origin and disallowed origin | Writes accept only the exact configured development origins; API CORS remains disabled. |
| Local mode; missing local DataSource or remote-target fixture | Physical operation unavailable before connection; no Django request. |
| Hosted mode; physical DataSource lookup | Existing Django workload grant and fresh snapshot behavior retained. |

Run focused dependency tests, route-level tests without dependency overrides,
and a browser-to-loopback smoke test. Existing tests that override
`admit_request` establish business logic but do not prove the runtime mode
switch. Keep a deployed gateway-to-runtime canary for hosted mode.

## Consequences and tradeoffs

One startup-resolved identity is enough for deterministic debugging but does
not model multiple browser users. Restart after changing the SDK session;
catalog membership and Team changes take effect on the next protected request.
Any holder of the local token can act as this actor, so private token handling,
browser request checks, loopback binding, and disposable-data constraints are
part of the design. The local DataSource
provider adds a small integration adapter, but keeps identity, application
authorization, and use cases shared.

## Remaining integration work

- Add administrator routes for managing grants and membership.
- Inventory future integrations that still use Django and define a clear
  unavailable result or local provider for each before claiming request-time
  independence for the Vite site.

## Related implementation

- [`api/app/auth/caller_assertions.py`](../../api/app/auth/caller_assertions.py)
- [`api/app/auth/boundary.py`](../../api/app/auth/boundary.py)
- [`api/backend/persistence/actor_membership.py`](../../api/backend/persistence/actor_membership.py)
- [`api/backend/domain/permission_rules.py`](../../api/backend/domain/permission_rules.py)
- [`api/backend/persistence/grants.py`](../../api/backend/persistence/grants.py)
- [`api/backend/integrations/django_data_sources.py`](../../api/backend/integrations/django_data_sources.py)
- [`api/backend/integrations/data_source_provider.py`](../../api/backend/integrations/data_source_provider.py)
- `metatablesadmin/.vscode/launch.json` and `metatablesadmin/scripts/dev.py`
- [Local runtime guide](../operations/local_runtime.md)
- [Inbound caller proof](../permissions/caller_assertions.md)
- [Application-owned actor membership](0008-local-actor-membership.md)

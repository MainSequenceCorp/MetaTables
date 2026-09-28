# ADR 0001: Public `metatables` Python package

Status: accepted for the Stage 1 package boundary, 2026-09-26.

Amended 2026-09-27 by [ADR 0006](0006-client-api-code-ownership.md):
server implementation and catalog migrations belong under `api/`, while
SDK-extracted MetaTables implementation belongs directly under `src/metatables/`,
with concept subpackages but no extra `client/` layer. The root `metatables`
package remains the public export facade. Earlier
source-layout statements below describe the initial port and are superseded.

Amended 2026-09-27 for SDK-owned authentication and platform helpers. The
`metatables` package depends on `mainsequence` for those shared capabilities,
while owning the MetaTables domain and client API.

Amended 2026-09-27 for the owner-directed Stage 2 full mirror. Replicate the
complete public Python interfaces of `mainsequence.meta_tables` and
`mainsequence.client.metatables` in `metatables`. ADR 0006 supersedes the
earlier requirement to retain their module layout. The
package root lazily exposes both source export sets; old SDK import retirement
and new-service HTTP behavior remain implementation work.

## Context

This repository is both a deployable FastAPI project and the future home of
the MetaTables Python client. The source SDK currently splits related code
between `mainsequence.meta_tables` (contracts, updater workflows, Alembic
helpers) and `mainsequence.client.metatables` (HTTP-facing objects). A
top-level package called `src` would make user imports depend on the source
directory layout and would not express the product's public name.

## Decision

The distribution and public import package are named `metatables`. Its files
live under `src/metatables/`, and an installed wheel must support
`import metatables`. The FastAPI entrypoint remains `api/app/main.py` for Main
Sequence discovery. The service implementation and catalog migrations belong
under `api/`; it imports its own `api.backend` modules. The public
`metatables` package contains only client code and never imports `api`, Django,
or DRF.

The package root remains lightweight. Importing it must not start FastAPI,
connect to a database, or initialize server integrations. The distribution depends on `mainsequence` for authentication, generic HTTP
transport, logging, instrumentation, and platform CodeRepository context. It
does not copy those implementations. The dependency direction is
`metatables` → `mainsequence`; SDK code outside the retired MetaTables trees
must not import the new distribution. MetaTables-specific HTTP models, dtype
conversion, local table interfaces, updaters, and Alembic helpers remain in
`metatables`. Users import the product as `metatables`; there is no
`metatables.client` package.

## Consequences and follow-up

The current scaffold's package discovery must install `metatables` from `src/`
while retaining `api` from the repository root. Stage 2 inventories both SDK
MetaTables trees, preserves their public root exports and behavior, and groups
the extracted implementation directly under `src/metatables/`. SDK-shaped deep
module paths are not a target. Client-side Alembic helpers and the service
catalog migrations under `api/backend/migrations/` have distinct ownership. This ADR does not define a
new HTTP route or imply compatibility with Django's `/api/v1/` wire contract.

# ADR 0006: Separate the MetaTables client from the API implementation

Date: 2026-09-27

Status: Accepted; structural relocation implemented, full operation parity and deployment verification pending

## Decision

This repository has two implementation areas:

1. `api/` contains everything ported from Django TS Manager. `api/app/` is the FastAPI transport and caller-proof boundary. `api/backend/` contains server contracts, domain rules, operations, integrations, persistence, and the independent catalog Alembic history.
2. `src/metatables/` contains everything extracted from the two MetaTables trees in `mainsequence-sdk`: HTTP-facing objects, SQLAlchemy authoring contracts, updater workflows, compiled SQL, dtype conversion, local DataSource interfaces, and client Alembic helpers. `src/metatables/__init__.py` only provides lazy public exports for `import metatables` and `from metatables import ...`.

`mainsequence` remains the owner of platform authentication, generic HTTP request handling, logging, tracing, and CodeRepository context. Client code imports those SDK facilities. API code does not import `mainsequence` or `metatables` models. The `metatables` package does not import `api`. Both sides parse wire payloads at their own boundary.

This supersedes ADR 0001's initial placement of service code under `src/metatables/` and its earlier SDK-shaped deep-layout plan. The **public root Python interface**, including names, signatures, and behavior, remains the parity target. Deep implementation paths in this unpublished package are not compatibility aliases. Do not create root-level re-export modules to mimic the old SDK tree.

## Implemented tree

```text
api/
  app/
    main.py
    auth/
    routes/
  backend/
    contracts/
    domain/
    operations/
    integrations/
    persistence/
    migrations/
      env.py
      versions/
src/metatables/
  __init__.py
  models.py
  updaters/
  migrations/
    templates/
  compiled_sql/
  local_data/
  dtype_codec.py
  hashing.py
  schema_names.py
  sqlalchemy_contracts.py
  time_index_table_refs.py
  future_registry.py
  pydantic_metadata.py
alembic.ini
pyproject.toml
```

`api/backend/migrations/` is the service catalog history. `src/metatables/migrations/` is the user's Alembic helper. The former retains its existing revision IDs; the move does not change or delete data. The large HTTP object implementation is currently one `models.py` module. A later split by table, update, DataSource, and payload concern requires behavior checks and is not a prerequisite for this ownership boundary.

## Dependency direction

```text
user code -> metatables root exports -> metatables modules -> mainsequence SDK
HTTP request -> api.app -> api.backend -> service catalog / Django APIs / physical DB
service Alembic -> api.backend.persistence models
```

The SDK does not import `metatables`. Django platform APIs remain explicit integrations for the service and, when necessary, for the SDK-backed client. `api` must not use a client model to implement a server action.

## Relocation record

- [x] Moved the five server concept packages from the intermediate `src/metatables/backend/` tree to `api/backend/`; rewired routes, tests, imports, and concept documentation.
- [x] Moved the existing service Alembic environment and revision files to `api/backend/migrations/`, updated `alembic.ini`, and retained revision IDs.
- [x] Moved SDK-extracted modules into `src/metatables/`. Folded the former nested HTTP `core.py` into `models.py`; moved local DataSource helpers to `local_data/` and updater modules to `updaters/`. No `client/` package remains.
- [x] Rewired root lazy exports, internal imports, client Alembic template/resource paths, package data configuration, and migration discovery in the existing test source.
- [x] Parsed the current Python files and resolved local `api.*` and `metatables.*` imports statically after flattening. Checked that `api/` has no `mainsequence` or client imports and the `metatables` package has no `api` imports.
- [x] Built a local wheel and imported both package trees, all 108 public root exports, client migration templates, and service revision assets from it.
- [x] Preserve the 84 declared public HTTP model method signatures against the recorded SDK source revision, and route one public method over the SDK request transport to FastAPI in a loopback test.
- [x] Add explicit release-origin selection through `METATABLES_API_URL`. Without it or a caller-set model root, TS HTTP models stop before transport; platform DataSource calls retain the Django API root.
- [ ] Verify a clean isolated installation, full method behavior, client/API operation parity, and deployed integration. The operation coverage gate remains red with 37 gaps; the majority of service routes do not exist yet.

The relocation does not authorize SDK removal, Django TS removal, catalog deletion, deployment, or a claim of client behavior parity.

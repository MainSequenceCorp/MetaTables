# metatables

Stage 1 is underway. The public Python package is `metatables` under `src/`;
the FastAPI entrypoint remains `api/app/main.py`. The current implementation
contains a pure time-index storage-layout contract and an independent catalog
foundation with fresh Alembic migrations. It exposes only signed-caller
contract validation and updater constants; no MetaTable data route is mounted.
Internal operations now cover bounded PostgreSQL table snapshots, physical
introspection, time-index tails, and a visibility-filtered schema graph. An
internal use case coordinates local grants, an
application operation check, the catalog journal, and PostgreSQL table
creation. No HTTP route invokes it yet. The HTTP layer has an ADR-0046 caller
assertion verifier, but no protected data route is exposed yet.

See the [concept documentation](docs/index.md) and
[Stage 1 checkpoint](docs/operations/phase1-baseline.md).

Stage 2 has placed the SDK-extracted code directly under `src/metatables/`
and the Django-ported service under `api/backend/`. The public `metatables`
exports are present. `METATABLES_API_URL` selects the FastAPI release origin
for TS HTTP models; calls fail before transport when it is absent. Most client
operations still lack service routes, so the client is not ready for general use.
Shared platform authentication, request transport, logging, and repository
context come from `mainsequence` on the `metatables_removal` working branch.
The SDK MetaTables code remains there until the new package works. See the
[Stage 2 mirror manifest](docs/python_package/mirror_manifest.md).

The implemented ownership boundary and remaining verification are recorded in
[ADR 0006](docs/adr/0006-client-api-code-ownership.md).


## Quickstart



```bash
# from the repo root
pip install -e .
# or, if uv is available:
uv pip install -e .
```

The scaffold intentionally does not generate `requirements.txt` or `uv.lock`.
Dependency policy belongs to the code repository and can be added explicitly when needed.

## FastAPI application

The FastAPI entrypoint is [api/app/main.py](api/app/main.py). Its location is part of
the Main Sequence discovery contract: deployable FastAPI applications use
`api/<name>/main.py` from the CodeRepository root. Keep the application under `api/` so
CodeRepository resource discovery can find it and associate it with the pushed Git
commit used by the CodeRepository image.

Run the hosted-style application from the CodeRepository root when a gateway
caller assertion is available:

```bash
uvicorn api.app.main:app --host 127.0.0.1 --port 8001
```

To run the library against a local MetaTables runtime, configure your local
PostgreSQL catalog, SDK login, client endpoint, and shared private token as
described in the [local library guide](docs/operations/local_runtime.md), then run:

```bash
metatables serve --local --migrate
```

This starts this package's API on loopback. Python clients connect directly
using `METATABLES_API_URL` and `METATABLES_LOCAL_TOKEN`. The SDK resolves User,
Organization, and Environment automatically; local admission creates no
membership or policy records. Catalog grants still control table access.
See the guide for installation, configuration, examples, and troubleshooting,
and
[ADR 0007](docs/adr/0007-local-mode-authentication-boundary.md) for the design.

Stage 1 now includes internal, UID-based MetaTable and Namespace grant
repositories with additive Namespace propagation. Protected routes use SDK
scope locally and catalog Organization admission when hosted. Both modes load
current Team membership and apply catalog object grants. Broader data APIs and
operation rules remain pending. See
[permissions](docs/permissions/README.md).

The local label catalog now stores Organization-scoped Label UIDs and links
to MetaTables and update nodes; search refresh remains Stage 1 work. See
[labels and search](docs/search/README.md).

An internal physical-operation journal records idempotent plans and
reconciliation-required outcomes. The internal PostgreSQL table-creation use
case connects that journal to a physical DataSource transaction, but no HTTP
route invokes it. See [catalog operations](docs/operations/catalog.md).

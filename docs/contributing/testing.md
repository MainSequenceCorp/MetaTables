# Testing

Install the [compatible local SDK](../client/installation-and-connection.md)
first, then install this project with development and documentation dependencies:

```bash
python -m pip install -e '.[dev,docs]'
python -m metatables.sdk_compat
python -m pytest -q
python -m scripts.check_boundaries
python -m scripts.check_client_api_coverage
python -m scripts.check_docs
python -m scripts.build_reference --check
ruff check --no-fix .
mkdocs build --strict
```

The suite includes contract/domain tests, SQLite catalog tests, API admission and
SDK-adapter tests, client-to-API wire tests, real loopback HTTP tests, provider
scaffold/TLS tests, and executable example tests. Loopback tests need permission
to bind local sockets. Tests inject identity and SDK responses where appropriate;
they do not claim a hosted SDK deployment has been verified.

## All database backends

Run `python -m scripts.test_databases` for the required SQLite, PostgreSQL,
TimescaleDB, MySQL and MSSQL gate. The [database matrix guide](database-backends.md)
describes Docker prerequisites, engine subsets, reports and cleanup. This common
API/client contract runs through the same Compose services locally and in CI;
required skipped tests fail the matrix.

## Disposable PostgreSQL

The normal run skips physical PostgreSQL tests unless explicit test URLs are set.
Install PostgreSQL server tools (`initdb`, `pg_ctl`, `createdb`) on `PATH`, then run:

```bash
python -m scripts.test_postgresql -q
```

The runner initializes a new temporary cluster, binds loopback on an available
port, creates separate `metatables_test_catalog` and `metatables_test_physical`
databases, applies packaged catalog migrations, and runs the full suite. It stops
and removes only that cluster afterward. A startup collision fails the run.
No existing cluster or database is reused.

If supplying your own disposable instance, tests require loopback URLs with those
exact database names in `METATABLES_TEST_CATALOG_URL` and
`METATABLES_TEST_PHYSICAL_URL`. Apply catalog migrations first. Physical tests use
random schemas or explicitly checked example tables and clean up their own
objects. Ordinary PostgreSQL tests do not establish Timescale extension behavior.

## Evidence and examples

The capability inventory lives in `tests/contracts/capabilities.json`. Its checks
compare actual resource methods, exports, CLI visibility, mounted routes, and
referenced behavior tests. A route listing is not a substitute for executing the
test. Signature and database-operation contracts live beside it; documentation is
not used as a test fixture store.

`tests/examples` executes the assets in `examples/`. Contract construction,
bound SQL, incremental frame shape, and SQLite persistence run without an API.
A PostgreSQL example test also creates the authored relations, persists producer
rows, and executes the compiled bound query in the disposable database. Network
workflows still require identity, visible resources, and a matching
physical source; guide prerequisites describe these conditions explicitly.

## Distribution

Build into an empty output directory, then check package contents:

```bash
python -m build
python -m scripts.check_distribution_sources
```

The distribution check requires exactly one wheel and one sdist in `dist/` and
compares packaged Python modules with current source. Also test importing the
wheel in a fresh environment with the compatible local SDK installed, and verify
both catalog migrations and application revision templates are packaged.
A compatible public SDK release or immutable revision is still a release
prerequisite; the current development setup intentionally uses the local SDK.

The [publishing workflows](releasing.md) install the locked public dependencies
and run the installed wheel smoke tests from outside the checkout. Both
development and stable uploads require the shared suite and PostgreSQL checks.

## Shared storage behavior

`tests/e2e/test_sqlite_runtime.py` runs the real client over loopback HTTP against
SQLite, an explicit SQLite file override, and PostgreSQL. Its one tutorial path
covers migrations, producers, reads, API restarts, unique grain, foreign keys, and
tail deletion. Local tests forbid platform DataSource/credential lookup and
PostgreSQL connections. SDK identity and hosted ingress are stubbed at their
boundaries; this does not verify a live platform login or Timescale extensions.

Run `python scripts/test_postgresql.py -q` for the complete suite, including a
disposable local PostgreSQL cluster. SQLite transaction, concurrent-write, type,
and rollback checks live in `tests/integrations/test_sqlite_operations.py`. The
normal suite can run without PostgreSQL, skipping its explicitly provisioned
cases. Real HTTP tests need permission to bind loopback sockets.

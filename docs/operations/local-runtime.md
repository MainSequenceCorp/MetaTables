# Run a local API

Local mode runs the same MetaTables API and Python client on your machine. It
stores the catalog and application tables in two separate SQLite files. An SDK
login and a Git checkout are required; the current branch does not need to be
registered in Main Sequence. No PostgreSQL service is needed.

Install the [compatible SDK and MetaTables](../client/installation-and-connection.md),
then run these commands from the checkout you want to develop:

```bash
mainsequence login
export METATABLES_API_URL=http://127.0.0.1:8001
export METATABLES_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
metatables serve --local --port 8001
```

Startup upgrades the catalog through the packaged Alembic history. Application
tables are created later through your migration provider. `--migrate` remains
accepted by the launcher; catalog upgrade is always performed in local mode.

Use the same checkout, API URL, private token, and SDK login in a second shell
for [the tutorial](../client/tutorial.md). Native Python clients need no browser
origin setting. Tokens belong in the process environment, outside version control.
The launcher verifies a loopback listening socket and disables proxy-header trust.
Browser writes additionally require an exact origin in
`METATABLES_LOCAL_ALLOWED_ORIGINS`.

## Storage and branch isolation

The default layout is:

```text
~/.local/share/metatables/<organization-uid>/<workspace-uid>/
    catalog.sqlite
    tables.sqlite
```

The workspace UID depends on authenticated Organization, canonical repository,
checkout directory, and branch. A different branch or checkout gets separate
files. Commits do not change that persistent identity. Restarting on the same
branch reuses its catalog, grants, migration revisions, and rows.

Set `METATABLES_LOCAL_STORAGE_DIR` to change the root directory. Set
`METATABLES_LOCAL_TABLES_FILE` to an absolute file or a filename relative to the
workspace directory to override application storage. An absolute SQLite
`METATABLES_CATALOG_DATABASE_URL` can override the catalog file. The files must
be distinct. Scope sidecars prevent accidentally reusing one override for
another branch or Organization; keep them alongside the database files.

Inherited PostgreSQL catalog URLs, hosted `METATABLES_DATA_SOURCE_UID` selection,
and the retired `LOCAL_DATA_SOURCES_FILE` setting are rejected at startup. Unset
those settings before launching locally. There is no fallback to platform storage.

## Context changes and access

The API freezes its SDK Git source at startup. Every local client request carries
its own SDK source facts. Changing branch or HEAD requires stopping the API and
client, then restarting both from the selected checkout. A mismatch returns 409
instead of silently switching a running producer's database.

`GET /runtime-context/` returns the authenticated `local_workspace` scope,
effective DataSource UID, Git provenance, SQL dialect, and capabilities. It does
not expose database file paths or credentials. Local UIDs are MetaTables-owned
and are never looked up or registered through the SDK directory.

The SDK supplies authenticated User and Organization identity. Local identity can
admit a user without seeded catalog membership, while explicit inactive membership
or a conflicting catalog policy denies access. Table grants remain enforced.
The same catalog authorization and operation journals are used in both modes.

## Migrations and SQLite limits

Run the normal `metatables migrations upgrade` command. The API authorizes the
registry, returns its selected SQLite file only through `migration-connection`,
and the common client Alembic runner upgrades that file before API finalization.
The API and migration client must share the same filesystem. Ordinary readers
and producers always use HTTP and never open database files.

SQLite enforces foreign keys, serializes writers, and has a 30-second connection
busy timeout; bounded physical operations use a 5-second lock timeout. The
catalog uses WAL and explicit write transactions. Catalog and table commits are
separate: use the usual [recovery workflow](recovery-and-observability.md) after
an uncertain physical outcome.

Only the default schema is supported (`public` is normalized to SQLite's default).
Use UUIDs, strings, booleans, signed integers, floating-point values, dates, UTC
timestamps, and JSON-compatible contracts. Timestamps have microsecond precision;
sub-microsecond values are rejected. Exact decimal, unsigned-64-bit, array, and
PostgreSQL JSONB contracts,
named schemas, and specialized index methods are rejected. SQLite does not
advertise PostgreSQL roles or Timescale features. SQL must be compiled for the
advertised dialect; arbitrary PostgreSQL SQL is not translated.

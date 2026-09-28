# Run a local API

Local mode is a standalone API for Python development. It requires an authenticated
SDK user and resolvable repository/Environment context at startup, plus a disposable
PostgreSQL catalog. It does not require a frontend.

After installing the compatible SDK and MetaTables:

```bash
mainsequence login
export METATABLES_CATALOG_DATABASE_URL=postgresql+psycopg2://postgres@127.0.0.1:5432/metatables_catalog
export METATABLES_API_URL=http://127.0.0.1:8001
export METATABLES_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
metatables serve --local --port 8001 --migrate
```

Create the disposable catalog database first. `--migrate` upgrades its schema;
it does not create the database or initialize application physical tables.
The launcher binds a loopback socket, passes its descriptor to the API, disables
proxy-header trust, and starts Uvicorn. If SDK identity cannot be resolved, startup
fails instead of substituting a caller from request headers.

Use the same private token and URL in a second client shell. Keep tokens out of
version control and logs. Browser-origin writes are denied by default. If an
explicit local browser client is needed, configure its exact loopback origin in
`METATABLES_LOCAL_ALLOWED_ORIGINS`; native Python clients need no origin setting.

## Local physical sources

The API can start without physical sources for catalog-only work. For storage
operations set `LOCAL_DATA_SOURCES_FILE` to a JSON file shaped like
[the example](../examples/local_data_sources.json). Replace all scope UIDs with
the authenticated Organization/Environment and your selected local source UID.
Use credentials for a disposable local database.

The file's top level contains only `data_sources`, a list of source objects. Each
source must be AVAILABLE, use `postgresql` or `timescale_db`, match its declared
scope, and use `localhost` or a loopback address. The capability map must provide
all recognized boolean flags. A source can allow read-only access while retaining
other capabilities; write operations still fail admission.

The file is read at startup. Restart to change its material. Hosted mode never
uses this fixture provider. Local source fixtures are different from the client's
DuckDB/SQLite file adapters.

Local identity can supply Organization scope without seeded membership rows.
Explicit inactive membership or a conflicting catalog policy denies access, and
resource grants are always enforced. Creating a local API does not grant access
to every existing catalog table.

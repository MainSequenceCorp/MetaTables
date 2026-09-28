# Use the MetaTables library with a local runtime

This guide is for a Python user who wants to run the MetaTables service on their
own computer and call it through the `metatables` library. The installed package
provides both the local service and the Python client.

## Requirements

- Python 3.13 or newer on macOS or Linux.
- The MetaTables package and its dependencies. Installation needs Git and
  access to the Main Sequence SDK Git dependency declared by this package.
- An authenticated, active Main Sequence User and a reachable platform backend.
- A Git working directory whose active, registered CodeRepositoryBranch has an
  assigned Environment. Run the service from this directory; the SDK uses its
  repository, branch, and HEAD to discover the Environment.
- A dedicated local PostgreSQL catalog database and credentials that can
  create and alter its schema.
- An available loopback port, default `8001`.

The SDK discovers your User, Organization, and Environment. There is no manual
identity configuration, release UID, actor file, or membership setup command.
Platform connectivity is needed for SDK identity discovery at startup.

## 1. Install the library

Create or activate a Python environment for your application. Install MetaTables
from the supplied project checkout or distribution. For a checkout:

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install /absolute/path/to/metatables
```

This installs the `metatables` and `mainsequence` commands. An existing
environment with the package installed can be reused.

## 2. Prepare the catalog database

Use a database dedicated to the local MetaTables catalog. It stores table
registrations, grants, Teams, and update state. It is separate from databases
containing physical table data.

For example, an existing local PostgreSQL administrator can run these
statements once, using a password of your choice:

```sql
CREATE ROLE metatables_local LOGIN PASSWORD 'replace-with-your-password';
CREATE DATABASE metatables_local_catalog OWNER metatables_local;
```

Set the connection URL in the shell where you will start the runtime and run
your Python application:

```bash
export METATABLES_CATALOG_DATABASE_URL='postgresql+psycopg2://metatables_local:replace-with-your-password@127.0.0.1:5432/metatables_local_catalog'
```

Use your actual PostgreSQL port, database, username, and password. URL-encode
reserved characters in the URL's username or password. The `--migrate` startup
option below applies this package's catalog migrations; no checkout-local
`alembic.ini` is needed.

## 3. Authenticate through the SDK

From the Git working directory whose branch should supply your Environment:

```bash
export MAINSEQUENCE_AUTH_MODE=jwt
mainsequence login
mainsequence doctor --check-connection
```

An existing valid login can be reused. To select another platform backend
before logging in:

```bash
mainsequence settings set-backend https://your-main-sequence-backend
```

An environment override such as `MAINSEQUENCE_ENDPOINT` must refer to the same
backend where you authenticated. The local runtime uses this developer session;
`MAINSEQUENCE_AUTH_MODE=runtime_credential` is rejected.

## 4. Start the local runtime

Set the client endpoint and generate a private token for this launch:

```bash
export METATABLES_API_URL='http://127.0.0.1:8001'
export METATABLES_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

Start the service in the background so your Python application can run from
the same shell and inherit the same configuration:

```bash
metatables serve --local --migrate &
METATABLES_RUNTIME_PID=$!
```

`--migrate` upgrades the catalog schema before serving requests. You can omit
it when the catalog is already current. The service binds to `127.0.0.1`,
validates its listening socket, and resolves the SDK identity once at startup.
The command supplies the internal local profile and listener configuration.

For another API port, pass `--port` and use the same port in
`METATABLES_API_URL`. To run in the foreground, omit `&`; clients in another
process must receive the same API URL and private token.

## 5. Call the library

The library reads `METATABLES_API_URL` and automatically includes the local
token on requests to an HTTP loopback endpoint. It keeps that token out of the
SDK's shared platform session. Python clients need no browser Origin header.

This example waits for the runtime and validates a table contract without
creating a physical table:

```bash
python - <<'PY'
import os
import time

import requests
from metatables import MetaTable

endpoint = os.environ["METATABLES_API_URL"]
headers = {"X-MetaTables-Local-Token": os.environ["METATABLES_LOCAL_TOKEN"]}
for attempt in range(60):
    try:
        requests.get(endpoint + "/", headers=headers, timeout=1).raise_for_status()
        break
    except requests.RequestException:
        time.sleep(1)
else:
    raise RuntimeError("Local MetaTables runtime did not become ready")

result = MetaTable.validate_contract(
    management_mode="external_registered",
    table_contract={
        "version": "relational-table.v1",
        "physical": {"schema": "public", "table_name": "orders"},
        "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
    },
)
print(result)
PY
```

Run your own application from the same configured environment:

```bash
python your_application.py
```

## Configuration reference

| Variable | Who uses it | Meaning |
| --- | --- | --- |
| `METATABLES_CATALOG_DATABASE_URL` | Local service | PostgreSQL connection URL for the independent catalog. |
| `METATABLES_API_URL` | Python client and CLI client commands | API root, normally `http://127.0.0.1:8001`. |
| `METATABLES_LOCAL_TOKEN` | Local service and Python client | Shared private token, at least 40 ASCII characters. Generate a new token for each launch. |
| `MAINSEQUENCE_AUTH_MODE` | SDK | Use `jwt` for the developer's authenticated session. |
| `MAINSEQUENCE_ENDPOINT` | SDK, optional | Platform endpoint override; normally use SDK settings instead. |
| `LOCAL_DATA_SOURCES_FILE` | Local service, optional | Absolute path to local physical DataSource connection snapshots. |

The shell commands above export configuration explicitly. `metatables serve`
does not automatically load a `.env` file. If you use an environment file,
load it into both the service and client environments.

## Identity and permissions

At startup the SDK obtains the authenticated User, their Organization, and
the Environment associated with the working directory's CodeRepositoryBranch.
The service freezes this identity for its lifetime. Restart after changing the
SDK login, Git branch, or Environment.

Local admission requires no seeded membership or Environment policy. It writes
no membership, policy, or grant records. An existing policy must match the SDK
Organization, and an explicitly inactive catalog member remains denied.

Table and Namespace grants still control object access. A fresh catalog has no
registered tables. Existing tables are visible only through the authenticated
User's current direct or Team grants. Grant and Team changes affect the next
request. Local mode does not supply blanket access to existing tables.

## Optional physical DataSources

Catalog operations and pure contract validation use no physical connection
fixture. Reads of physical data, introspection, and DDL need a local DataSource
snapshot as well as the relevant catalog registration and object grants.

Set `LOCAL_DATA_SOURCES_FILE` to the absolute path of a private JSON file before
starting the service. Its top-level object must contain exactly
`{"data_sources": [...]}`. Each source entry requires:

| Field | Value |
| --- | --- |
| `data_source_uid` | Canonical UUID matching the catalog table's DataSource. |
| `organization_uid` | Canonical UUID matching the SDK Organization. |
| `organization_environment_uid` | Canonical UUID matching the SDK Environment. |
| `class_type` | `postgresql` or `timescale_db`. |
| `status` | `AVAILABLE`. |
| `storage_access_mode` | `read_write`, `read_only`, or `disabled`. |
| `capabilities` | Every capability declared by the package's `CAPABILITIES` set, with boolean values describing database support. |
| `connection` | Connection settings listed below. |

The `connection` object requires `host`, integer `port`, `database_name`,
`database_user`, `ssl_mode`, and `default_schema`. The host must be a numeric
loopback address or `localhost`. It accepts optional string-or-null values for
`password`, `default_charset`, `connection_timezone`, `tls_ca_certificate`,
`tls_client_certificate`, and `tls_client_key`.

Include all these capability keys, setting each to `true` or `false` according
to the physical database's support:

```text
supports_postgresql_connection
supports_readonly_sql
supports_dynamic_tables
supports_table_registration
supports_table_introspection
supports_compiled_select
supports_compiled_insert
supports_compiled_update
supports_compiled_upsert
supports_compiled_delete
supports_table_ddl
supports_schema_migrations
supports_time_indexed_fetch
supports_timescale_extension
supports_hypertables
supports_compression_policy
supports_retention_policy
```

Scope UIDs can be obtained through `User.get_authenticated_user_details()` and
`resolve_organization_environment_uid()` in the Main Sequence SDK. These
resource bindings are for the optional physical fixture; local actor identity
is still resolved automatically at startup.

Use a disposable local physical database, keep the credential file out of
source control, and restrict it to your user. The file supplies connection
material; it does not register tables or grant access. Restart after changing
the file. Without a file, the provider is empty and physical operations are
unavailable. A malformed or unreadable configured file fails startup. Local
mode never obtains a Django runtime connection or release grant.

## Stop the runtime

For the background process started above:

```bash
kill "$METATABLES_RUNTIME_PID"
wait "$METATABLES_RUNTIME_PID"
unset METATABLES_LOCAL_TOKEN
```

For a foreground process, use Ctrl-C.

## Troubleshooting

| Problem | Check |
| --- | --- |
| `metatables` command missing | Activate the environment where you installed this package. |
| Missing local token | Generate and export `METATABLES_LOCAL_TOKEN` before starting the service; clients must inherit the same value. |
| SDK identity unavailable | Login, endpoint settings, connectivity, User active status, and branch registration. |
| Branch context unavailable | Run from the intended Git project on an attached branch with a resolvable remote and an active CodeRepositoryBranch assigned to an Environment. |
| Catalog unavailable / 503 | PostgreSQL is running, the URL and credentials are correct, and migrations have been applied. |
| Local API 401 | Client and service URL/token configuration match. |
| Local API 403 | Existing policy scope conflict, explicitly inactive membership, or missing operation permission. |
| Table 404 or empty results | SDK Organization/Environment scope, catalog registrations, and current object grants. |
| Physical operation unavailable | Optional DataSource file, matching source and scope UIDs, connection settings, storage mode, and capabilities. |
| Port already in use | Stop the existing listener or choose another `--port` and matching client API URL. |

Local mode uses the service's implemented API operations. Some extracted
library methods still lack complete service routes; starting locally does not
implement those methods. The [client operation map](../python_package/http_operation_map.md)
records current coverage.

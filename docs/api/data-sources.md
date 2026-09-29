# DataSource management API

The MetaTables API owns database registrations. Its Python client and Admin site
both use these endpoints; neither calls a platform DataSource service. Registration
stores connection settings and platform Secret UIDs, never password or private-key
values. The API resolves current Secret values when opening a connection.

PostgreSQL, TimescaleDB, MySQL and Microsoft SQL Server (MSSQL) support this
management lifecycle and the complete table workflow on the selected runtime source. See the [engine support matrix](../concepts/data-sources.md#supported-engines-and-operations).
The caller selects `class_type`; the API does not infer an engine from the host
name or inspect a database server to choose one. Validation connects with the
selected driver and runs `SELECT 1`. For `timescale_db`, that probe does not
verify that the TimescaleDB extension is installed in the target database.

Initialize the runtime through [Settings bootstrap](../operations/catalog-migrations.md)
before using this registry API. The active runtime DataSource hosts the system catalog
and default application tables. It exposes `can_manage: false` here in both modes;
configuration, inspection and selection belong to Settings. Other registrations cannot
replace it by setting `is_default`.

The Admin site's **Data Sources** section also manages pre-bootstrap runtime candidates
through `/runtime-source-candidates/`. These registrations can be created before the
hosted catalog exists. Settings lists eligible PostgreSQL, TimescaleDB, MySQL and MSSQL candidates and
selects one by UID through `/runtime-bootstrap/hosted/select/` while Local is active or
`/runtime-bootstrap/select/` in Hosted mode. Selection does not itself switch runtime mode.

Registry management mutations are hosted-only. Local mode exposes the workspace SQLite
source as read-only metadata with `can_manage: false`; all POST, PATCH and DELETE
operations below return `409 local_data_source_is_runtime_managed`. Hosted mode
rejects SQLite records with `hosted_runtime_rejects_local_storage`, including
records introduced outside this API. The same binding guards table operations
and migration connections before credentials or file paths can be returned.

## Install drivers on the API server

PostgreSQL/TimescaleDB use the included psycopg2 driver. The package also includes
pyodbc for MSSQL; SQLite is built in. For MySQL, install its optional extra in
the environment running the API, using the same package revision as the API:

```sh
python -m pip install 'mainsequence-metatable[mysql]'
# From a source checkout instead:
python -m pip install -e '.[mysql]'
```

MSSQL also requires **Microsoft ODBC Driver 18 for SQL Server** and the operating
system's ODBC driver manager. Follow Microsoft's installation instructions for
[Linux](https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server)
or [macOS](https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/install-microsoft-odbc-driver-sql-server-macos).
The API uses the installed driver name `ODBC Driver 18 for SQL Server`.
The Admin browser and Python HTTP client do not connect to databases directly.

The API host must be able to reach the registered database. Password and TLS Secret
UIDs must be accessible through the API process's ordinary SDK Secret context.
The SDK's Environment requirement for Secrets remains unchanged; local SQLite
uses no Secret and does not need a registered branch.

## Routes

| Method and path | Behavior |
| --- | --- |
| `GET /data-sources/` | List public metadata; `search` matches display names, `limit` is 1–500 and `offset` starts at zero. |
| `POST /data-sources/` | Create a registration; returns `201`. Does not connect to the database. |
| `GET /data-sources/{uid}/` | Read one registration. |
| `PATCH /data-sources/{uid}/` | Change display name, access mode, default, or replace the complete connection configuration. |
| `POST /data-sources/{uid}/validate/` | Resolve Secrets, connect using the selected engine, run `SELECT 1`, and close the connection. |
| `DELETE /data-sources/{uid}/` | Remove an unused, nondefault registration; returns `204`. Preserves physical data and Secrets. |

Responses include `uid`, `display_name`, `class_type`, `status`,
`storage_access_mode`, `is_default`, `can_manage`, `created_at`, `configuration`,
and `capabilities`. Only Organization admins receive configuration and Secret UIDs;
others receive `configuration: null` and `can_manage: false`. SQLite configuration
is always hidden and its file path is controlled by the launcher.

Creation requires `display_name`, `class_type`, and `configuration`.
`storage_access_mode` defaults to `read_write`; `is_default` defaults to `false`.
Use `read_only` to block table writes and `disabled` to block connections and
Secret resolution. A configured `AVAILABLE` status is not a continuous health
check: explicitly validate after registration or a configuration change.

## Connection configuration

All remote engines require `host`, `database_name`, and `database_user`.
`password_secret_uid` is a UUID referencing a platform Secret. It is required
for the selected hosted runtime, including databases that otherwise permit
passwordless administrator connections: caller credentials are derived from it.
Plaintext passwords, connection strings, arbitrary driver options, and unknown
fields are rejected. Ports must be between 1 and 65535.

| Engine | Options and defaults |
| --- | --- |
| `postgresql`, `timescale_db` | `port: 5432`, `default_schema: "public"`, `ssl_mode: "require"`; TLS modes: `disable`, `allow`, `prefer`, `require`, `verify-ca`, `verify-full`. |
| `mysql` | `port: 3306`, `default_schema` equal to `database_name`, `default_charset: "utf8mb4"`, `ssl_mode: "verify-full"`; TLS modes: `disable`, `require`, `verify-ca`, `verify-full`. Character sets: `utf8mb4`, `utf8`, `latin1`, `ascii`. |
| `mssql` | `port: 1433`, `default_schema: "dbo"`, `encrypt: true`, `trust_server_certificate: false`. Uses SQL Server username/password credentials. |

PostgreSQL and MySQL accept optional `tls_ca_secret_uid`,
`tls_certificate_secret_uid`, and `tls_key_secret_uid`. Supply client certificate
and key together. These reference PEM Secret values; temporary private files are
removed when the connection closes. `verify-full` verifies certificate identity;
`require` requests encryption without certificate identity verification. MySQL
validation also checks the negotiated TLS cipher and rejects an unencrypted session.

MSSQL uses the API server's certificate trust store. `encrypt: true` and
`trust_server_certificate: false` require encrypted, certificate-verified
connections. MSSQL does not accept PostgreSQL TLS fields. See Microsoft's
[connection string documentation](https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/connection-string-keywords-and-data-source-names-dsns)
and the [PyMySQL connection options](https://pymysql.readthedocs.io/en/latest/modules/connections.html).

## Examples and Admin workflow

The [DataSource guide](../concepts/data-sources.md) includes Python registrations
for each engine. The [examples folder](../examples/data_sources/README.md) supplies
JSON bodies and a small client script. Those same bodies can be submitted to
`POST /data-sources/` using the deployment's normal ingress credentials.

In MetaTables Admin, open **Data Sources → Register source**, choose an engine,
fill in connection settings and Secret UIDs, and save. The form supplies the
engine's defaults and only its supported TLS options. Open the saved source to
validate, edit, disable, or remove it. Table-capable sources also offer default
selection. All hosted engines use the same bootstrap and table APIs.

For a configuration edit, submit the complete configuration rather than a nested
partial patch. The registration's engine cannot change; create another registration
for a different engine. The default schema of a referenced source cannot change.

## Failures and protections

- `403`: another caller tried to manage the registration or replace its default.
- `404`: the registration does not exist.
- `409`: a source is disabled during validation, referenced/default during deletion,
  has a protected schema, lacks table capabilities for default selection, or the
  operation conflicts with the runtime's fixed storage binding.
- `422`: invalid engine, configuration, field type, or Secret UID.
- `503`: connection validation failed, including unavailable drivers or Secrets.
  Driver diagnostics and credentials are not returned. Validation failure records
  `FAILED`; a later successful validation records `AVAILABLE`.

Remote probes use ten-second connection/query timeouts. Default replacement and
deletion protections are checked by the API, including pending physical operations.
Removing a registration never provisions, drops or deletes a database or Secret.

## Database privileges and SQL behavior

The runtime database must already exist. Its API database user needs permission
to create and alter system tables, constraints and indexes during explicit setup,
and the corresponding privileges for approved application migrations. MySQL 8.4
uses the selected database as its SQL schema. SQL Server 2022 uses `dbo` for the
system schema; application providers may use approved schemas in that database.

The API database login manages native caller identities as well as schema. PostgreSQL
requires `CREATEROLE`, ownership of the runtime database and management rights on
`mt_owner` if it already exists. It stores the catalog in the private `metatables`
schema. MySQL requires account/role administration, privilege disclosure and grant
rights on the selected database, `TRIGGER` visibility, and permission to cancel
other caller sessions. SQL Server requires login/user/role administration,
`VIEW DEFINITION` and grant management. Managed database services must provide
these capabilities; missing permissions leave caller SQL disabled.

Hosted sources require a password Secret to derive per-User database credentials.
MySQL global mandatory roles are unsupported. Registration admits ordinary tables
only; it does not transfer external ownership. Privileged routines and triggers
must not provide owner access, and registered foreign keys must use `RESTRICT` or
`NO ACTION`. Setup and schema changes verify these safeguards, while the database
checks permissions during each query. See [security](../security/index.md).

MySQL uses `pyformat` parameters and SQL Server uses ordered `qmark` parameters.
Both share the normal compiled SQL endpoint and limits. SQL Server upserts use a
parameterized `MERGE` with `HOLDLOCK`; MySQL uses `ON DUPLICATE KEY UPDATE`.
Timescale extension operations remain specific to TimescaleDB.

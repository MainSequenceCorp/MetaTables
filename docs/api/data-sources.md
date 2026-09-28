# DataSource management API

The MetaTables API owns database registrations. Its Python client and Admin site
both use these endpoints; neither calls a platform DataSource service. Registration
stores connection settings and platform Secret UIDs, never password or private-key
values. The API resolves current Secret values when opening a connection.

PostgreSQL, TimescaleDB, MySQL and Microsoft SQL Server (MSSQL) support this
management lifecycle. MySQL and MSSQL do not yet support table operations or
default selection. See the [engine support matrix](../concepts/data-sources.md#supported-engines-and-operations).

## Install drivers on the API server

PostgreSQL/TimescaleDB use the included psycopg2 driver. SQLite is built in. For
MySQL and MSSQL, install the corresponding extras in the environment running the
API, using the same package revision as the API:

```sh
python -m pip install 'mainsequence-metatable[mysql,mssql]'
# From a source checkout instead:
python -m pip install -e '.[mysql,mssql]'
```

MSSQL also requires **Microsoft ODBC Driver 18 for SQL Server** and the operating
system's ODBC driver manager. Follow Microsoft's installation instructions for
[Linux](https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server)
or [macOS](https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/install-microsoft-odbc-driver-sql-server-macos).
The API uses the installed driver name `ODBC Driver 18 for SQL Server`.
The Admin browser and Python HTTP client need no database drivers.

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
and `capabilities`. Only the creator receives configuration and Secret UIDs;
others receive `configuration: null` and `can_manage: false`. SQLite configuration
is always hidden and its file path is controlled by the launcher.

Creation requires `display_name`, `class_type`, and `configuration`.
`storage_access_mode` defaults to `read_write`; `is_default` defaults to `false`.
Use `read_only` to block table writes and `disabled` to block connections and
Secret resolution. A configured `AVAILABLE` status is not a continuous health
check: explicitly validate after registration or a configuration change.

## Connection configuration

All remote engines require `host`, `database_name`, and `database_user`.
`password_secret_uid` is an optional UUID referencing a platform Secret.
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
selection. MySQL and MSSQL display their current table-operation limitation.

For a configuration edit, submit the complete configuration rather than a nested
partial patch. The registration's engine cannot change; create another registration
for a different engine. The default schema of a referenced source cannot change.

## Failures and protections

- `403`: another caller tried to manage the registration or replace its default.
- `404`: the registration does not exist.
- `409`: a source is disabled during validation, referenced/default during deletion,
  has a protected schema, or lacks table capabilities for default selection.
- `422`: invalid engine, configuration, field type, or Secret UID.
- `503`: connection validation failed, including unavailable drivers or Secrets.
  Driver diagnostics and credentials are not returned. Validation failure records
  `FAILED`; a later successful validation records `AVAILABLE`.

Remote probes use ten-second connection/query timeouts. Default replacement and
deletion protections are checked by the API, including pending physical operations.
Removing a registration never provisions, drops or deletes a database or Secret.

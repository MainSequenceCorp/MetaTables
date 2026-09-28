# DataSources

A DataSource is a database registration in the connected MetaTables catalog.
It has a stable UID, engine, display name, connection configuration and storage
access mode. It is independent of namespaces: tables in different namespaces can
use the same source. Physical table identity is source UID, schema and table name.

The API owns source registration and chooses its table-workflow default. The
Python client and Admin site use the same management API for PostgreSQL, MySQL,
and Microsoft SQL Server (MSSQL). TimescaleDB is a PostgreSQL engine variant.
Local startup registers a SQLite source scoped to the current Git workspace.
SQLite requires no platform Secret or registered branch.

## Supported engines and operations

| Database | API `class_type` | Registration, configuration, validation, removal | Table reads/writes, registration and migrations | Default port / schema |
| --- | --- | --- | --- | --- |
| PostgreSQL | `postgresql` | Supported | Supported | `5432` / `public` |
| TimescaleDB | `timescale_db` | Supported | Supported, including Timescale capabilities | `5432` / `public` |
| MySQL | `mysql` | Supported | Not implemented | `3306` / database name |
| Microsoft SQL Server | `mssql` | Supported | Not implemented | `1433` / `dbo` |
| SQLite | `sqlite` | Launcher registration; API validation and management | Supported within the [local SQL limits](../operations/local-runtime.md) | API-controlled file / `public` |

MySQL and MSSQL support connection management. Successful connection validation
means the API can connect and execute `SELECT 1`; it does not enable table
operations. They advertise no table capabilities and cannot be the table-workflow
default. The API rejects unsupported operations rather than treating these engines
as PostgreSQL. DuckDB remains unsupported.

See the [DataSource API guide](../api/data-sources.md) for configuration fields,
engine-specific examples, error behavior and API-server driver installation.

The catalog connection is configured separately with
`METATABLES_CATALOG_DATABASE_URL`; it must be available before source lookup.
A registered source marked `is_default` supplies `/runtime-context/`.
`METATABLES_DATA_SOURCE_UID` can select another registered source in hosted mode.

## Register a database

Create credentials with the ordinary SDK Secret API, in the API's platform
Environment, and use the resulting Secret UID in the registration. SDK Secret
operations keep their existing Environment requirement. The API performs Secret
lookup in its own SDK context; the MetaTables client does not fetch credentials.

```python
from metatables import DataSource

source = DataSource.register(
    display_name="Analytics",
    class_type="postgresql",
    configuration={
        "host": "database.example.com",
        "port": 5432,
        "database_name": "analytics",
        "database_user": "metatables",
        "ssl_mode": "verify-full",
        "default_schema": "public",
        "password_secret_uid": "00000000-0000-0000-0000-000000000001",
        "tls_ca_secret_uid": "00000000-0000-0000-0000-000000000002",
    },
    is_default=True,
)
source.check_connection()
source.configure(storage_access_mode="read_only")
```

Replace the example Secret UIDs with existing accessible Secrets. Optional
`tls_certificate_secret_uid` and `tls_key_secret_uid` configure client TLS.
Plaintext password and TLS fields are rejected. Secret values are resolved when a
connection is opened and are not cached in the registry or returned by its API.

## Register MySQL or MSSQL

Both use ordinary password Secret UIDs. Install the matching driver on the API
server before validating a connection; client installations do not need drivers.

```python
from metatables import DataSource

mysql = DataSource.register(
    display_name="Warehouse MySQL",
    class_type="mysql",
    configuration={
        "host": "mysql.example.com",
        "database_name": "analytics",
        "database_user": "metatables",
        "password_secret_uid": "00000000-0000-0000-0000-000000000001",
        "ssl_mode": "verify-full",
    },
)
mysql.check_connection()

mssql = DataSource.register(
    display_name="Warehouse SQL Server",
    class_type="mssql",
    configuration={
        "host": "sqlserver.example.com",
        "database_name": "analytics",
        "database_user": "metatables",
        "password_secret_uid": "00000000-0000-0000-0000-000000000001",
        "encrypt": True,
        "trust_server_certificate": False,
    },
)
mssql.check_connection()
```

Use the editable [registration examples](../examples/data_sources/README.md) to
supply your own host, database, user and Secret UIDs. MySQL's schema is its database
name. SQL Server's default schema is `dbo`; its certificate trust is configured on
the API server.

## Manage registrations

MetaTables Admin's Data Sources page supports registration, configuration,
validation, default selection for table-capable engines, disablement and removal. Registered sources expose
supported capabilities. Capability flags are derived from the implemented adapter;
callers cannot enable unsupported database operations.

All admitted callers can inspect public source metadata. Only the creator can
manage a registration or view its configuration and Secret references. Replacing
an existing default also requires ownership of that default. These are application
User UID checks, without platform ownership columns or policy.

`read_only` prevents storage writes; `disabled` prevents storage access and Secret
resolution. Connection validation updates the source's availability status. The
creator can correct configuration and validate again. Referenced sources and the
current default cannot be removed. Source removal preserves database contents and
platform Secrets. Changing credentials means updating the referenced platform
Secret or selecting another Secret UID.

The management API is `/data-sources/`, `/data-sources/{uid}/` and
`POST /data-sources/{uid}/validate/`. Local SQLite file paths are controlled by the
API launcher and are never writable through these endpoints.

To use the Admin site, open **Data Sources → Register source**, select the engine,
fill in the connection fields and Secret UIDs, and save. Engine selection sets the
port, schema and TLS defaults. Open the saved registration and choose **Validate
connection**. Its detail page shows availability, access mode and table capabilities.
Use the configuration form to replace connection settings, select **Disable** to
block new connections, or **Remove registration** to remove an unused entry.

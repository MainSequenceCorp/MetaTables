# Django DataSource runtime integration

The independent service owns MetaTable permissions and physical operations.
Django Connections remains authoritative for physical DataSource configuration,
credentials, capabilities, and the release-to-DataSource grant. A MetaTables use
case checks its own permission and Environment scope before requesting a
DataSource connection. The integration client never treats Django's response as
permission to read or modify a MetaTable.

## Workload authentication and grant

The release receives `MAINSEQUENCE_AUTH_MODE=runtime_credential`,
`MAINSEQUENCE_RUNTIME_CREDENTIAL_ID`, and
`MAINSEQUENCE_RUNTIME_CREDENTIAL_SECRET`. The adapter exchanges them at
`POST /api/v1/runtime-credentials/token/` for a short-lived access token and
calls `GET /api/v1/data-sources/{uid}/runtime-connection/` with that token.
`MAINSEQUENCE_ENDPOINT` selects the Django origin; it defaults to the platform
origin used by the current SDK. The JWT is cached until shortly before expiry.
The connection response is fetched for each operation, so Django grant
revocation, DataSource removal, and access-mode changes are observed on the
next fetch. A rejected access token causes one fresh exchange and retry.

Django verifies the revision-bound FastAPI workload, its Organization and
Environment, and an active grant to the exact DataSource. An Organization
administrator grants and revokes this relationship in Django. A grant may name
an externally registered, same-Organization DataSource. It is not inferred
from a release name, caller UID, or the Environment's default DataSource.
See the [Django ADR](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/fc7f42489ac3f353618f8d71e93dabe0c50b6dad/docs/connections/adr/adr-0013-metatables-runtime-data-source-access.md).

## Response and local validation

The Django response contains source, Organization, and Environment UIDs;
class type, status, storage access mode, and 17 capability booleans; and the
connection host, port, database, user, password, SSL mode, schema, optional
charset/timezone, and configured TLS CA/client certificate/client key.
`DjangoDataSourceClient.get` requires expected UIDs from trusted local context
and rejects any mismatch or malformed response. It maps capability flags into
`DataSourceCapabilities`, which the physical operation must check before use.
The PostgreSQL connection factory also requires the current DataSource status
to be `AVAILABLE`; a provisioning, degraded, failed, or unknown status stops
the operation before a database connection is opened.
Connection settings and their containing snapshot suppress `repr` to keep
secrets out of routine debugging output. Callers must not log or persist the
response or build unredacted error messages from it.

The API returns the configured host. Django applies a `LOCAL_CLOUD` host
rewrite inside its own process. The PostgreSQL connector accepts an explicit
host resolver for this case; production uses the configured host. It opens a
driver connection with the selected access and capability checked first,
writes configured TLS PEM to private temporary files, and removes those files
when the connection closes or fails. It never builds a password-bearing URI.
The internal [PostgreSQL table-creation adapter](../operations/postgresql_table_creation.md) now executes transactional DDL from a normalized contract. Other SQL operations and MySQL/MSSQL drivers remain open. An internal [migration-role issuer](../operations/migration_credentials.md) now provisions short-lived PostgreSQL login and owner roles; an authorized API response and client connection descriptor are still pending.

## Failure behavior

| Condition | Integration code | Use-case handling |
| --- | --- | --- |
| Missing/revoked grant or missing DataSource | `data_source_not_available` | Stop the operation; never use a cached connection. |
| Disabled source or other runtime denial | `data_source_runtime_access_denied` | Stop the operation. |
| Django network/server outage | `django_unavailable` | Return a service-unavailable outcome; do not fall back to stale material. |
| Invalid workload credential | `runtime_credential_rejected` | Stop and surface a service configuration/outage outcome. |
| Malformed response or wrong UID scope | `invalid_django_data_source_response` or `django_data_source_scope_mismatch` | Stop before opening a physical connection. |

The adapter's focused tests cover token reuse, a revoked grant observed on the
next fetch, one retry after token rejection, UID mismatch, malformed flags,
and secret-safe outage errors. Connector tests verify TLS file permissions and
cleanup, secret-safe driver failures, and read-only admission. A deployed
PostgreSQL/Timescale connection test with and without configured CA or mutual
TLS remains required before claiming physical-operation parity. The Django
endpoint's focused tests cover its grant, schema, and secret response
independently.

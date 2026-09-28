# Configuration

Configure platform identity through the Main Sequence SDK. MetaTables does not
implement a second platform HTTP client or token exchange.

| Setting | Consumer | Purpose |
| --- | --- | --- |
| `METATABLES_API_URL` | Python client / CLI | Explicit base URL for table resource requests. |
| `METATABLES_CATALOG_DATABASE_URL` | API / catalog migrations | PostgreSQL connection URL for the service catalog. |
| `LOCAL_MODE` | API | Exact `true` or `false`; must agree with runtime profile. |
| `METATABLES_RUNTIME_PROFILE` | API | `local` or `hosted`; defaults to hosted. |
| `METATABLES_LOCAL_TOKEN` | Local launcher and client | Private ASCII token of at least 40 characters. |
| `METATABLES_LOCAL_ALLOWED_ORIGINS` | Local API | Comma-separated exact loopback HTTP(S) origins with explicit ports; empty by default. |
| `LOCAL_DATA_SOURCES_FILE` | Local API | JSON file of scoped loopback PostgreSQL-compatible sources. |
| `METATABLES_LOCAL_DATA_PATH` | File adapters | Common local storage directory. |
| `DUCKDB_PATH` / `SQLITE_PATH` | File adapters | Adapter-specific storage location. |

The local launcher supplies `METATABLES_LOCAL_BIND_HOST`,
`METATABLES_LOCAL_BIND_PORT`, and `METATABLES_LOCAL_LISTENER_FD`. Do not fabricate
those values to enable local mode in a hosted process. Runtime-credential mode
cannot enable the local profile.

Hosted SDK configuration must supply a workload session for DataSource access
and trusted caller-verifier settings. Use the SDK's own configuration contract;
MetaTables passes no user-supplied issuer, key URL, or target scope to verification.
The [SDK capability check](../client/installation-and-connection.md) establishes
interface availability, not deployment credentials or network readiness.

Catalog PostgreSQL and physical PostgreSQL can be separate databases and hosts.
The catalog stores descriptions, identities, permissions, and state; application
rows remain in the physical source. SQLite catalogs are test fixtures only.

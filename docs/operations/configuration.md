# Configuration

Configure platform identity through the Main Sequence SDK. MetaTables does not
implement a second platform HTTP client or token exchange.

| Setting | Consumer | Purpose |
| --- | --- | --- |
| `METATABLES_API_URL` | Python client / CLI | Explicit base URL for table resource requests. |
| `METATABLES_CATALOG_DATABASE_URL` | API / catalog migrations | PostgreSQL catalog URL when hosted; optional absolute SQLite catalog file override when local. |
| `METATABLES_LOCAL_RUNTIME` | API | Sole runtime switch: exact `true` selects local execution; `false` or unset selects hosted execution. |
| `METATABLES_LOCAL_TOKEN` | Local launcher and client | Private ASCII token of at least 40 characters. |
| `METATABLES_LOCAL_ALLOWED_ORIGINS` | Local API | Comma-separated exact loopback HTTP(S) origins with explicit ports; empty by default. |
| `METATABLES_DATA_SOURCE_UID` | Hosted API | Optional registered MetaTables DataSource UID overriding the catalog default. |
| `METATABLES_LOCAL_STORAGE_DIR` | Local API | Root for branch-scoped catalog and table files; defaults to `~/.local/share/metatables`. |
| `METATABLES_LOCAL_TABLES_FILE` | Local API | Absolute file or workspace-relative filename for application tables. |

The local launcher supplies `METATABLES_LOCAL_BIND_HOST`,
`METATABLES_LOCAL_BIND_PORT`, and `METATABLES_LOCAL_LISTENER_FD`. Do not fabricate
those values to enable local mode in a hosted process. Runtime-credential mode
cannot enable the local runtime. The profile is derived internally from
`METATABLES_LOCAL_RUNTIME`; there is no second environment variable to set.

Configure the API’s SDK session for ordinary platform Secret access and supply
trusted caller-verifier settings. Use the SDK's own configuration contract;
MetaTables passes no user-supplied issuer, key URL, or target scope to verification.
The [SDK capability check](../client/installation-and-connection.md) establishes
interface availability, not deployment credentials or network readiness.

Catalog PostgreSQL and physical PostgreSQL can be separate databases and hosts.
The catalog stores descriptions, identities, permissions, and state; application
rows remain in the physical source. Local mode uses separate SQLite files for both stores.

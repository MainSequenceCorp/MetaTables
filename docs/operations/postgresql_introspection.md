# PostgreSQL physical introspection

The internal `api.backend.operations.introspect_table.introspect_table` use case
refreshes the stored shape of one catalog MetaTable. It requires a trusted
actor, a local edit grant, and the application's operation decision. The
physical identity comes from the visible catalog record, and current
DataSource connection material comes from Django's release-granted route.

The PostgreSQL adapter requires read storage access and
`supports_table_introspection`. It reads columns, indexes, and constraints in
a read-only transaction with statement and lock timeouts. A table with no
visible columns returns `physical_table_not_found`; database errors return a
credential-safe code. The returned shape matches the Django introspection
snapshot keys: `dialect`, `schema_name`, `table_name`, `columns`, `indexes`, and
`constraints`.

After physical inspection, the use case locks the owning Environment and
checks the local edit grant, operation decision, and physical binding again.
It stores the snapshot only when the catalog still names the same DataSource,
schema, and table. It does not change the normalized table contract or mark a
reserved table active. Catalog healing and Alembic finalization remain
separate operations.

`POST /meta-tables/{uid}/introspect/` now connects the mirrored public client
to this use case. The route requires the local edit grant, uses the current
release-granted Django DataSource connection, and returns `ok`, the MetaTable
UID, and the saved snapshot. The client/API test verifies denial before any
DataSource call, successful snapshot persistence and client update, and grant
revocation. The application uses that edit grant as this route's operation
rule; management-grant semantics remain for Stage 2. The Stage 1 physical gate
still needs grant revocation during inspection, changed physical identity,
missing physical table, capability denial, and real PostgreSQL metadata against
an isolated synthetic table.

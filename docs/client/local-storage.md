# Local development storage

Start a [local MetaTables API](../operations/local-runtime.md) to develop without
platform databases. The API selects SQLite for its catalog and application data.
Your application uses the same resources, readers, producers, and migration
commands as it does with a hosted API.

The [tutorial](tutorial.md) is the complete executable example. Storage is selected
at API startup with `METATABLES_LOCAL_STORAGE_DIR` and, optionally,
`METATABLES_LOCAL_TABLES_FILE`. The client discovers the effective source through
`GET /runtime-context/`; it does not select a database engine or open a local file.

SQLite files persist across restarts and are isolated by canonical repository,
checkout, and branch. Restart the API and client when Git source changes. The migration
client needs access to the API-selected file, while ordinary client operations
need only the API URL, SDK identity, and private local token.

The breaking interface removals and rationale are recorded in
[ADR 0001](../adr/0001-unified-api-storage-and-local-sqlite.md).

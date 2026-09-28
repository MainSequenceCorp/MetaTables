# Architecture decisions

Architecture decision records explain proposed and accepted changes to
MetaTables. A **Proposed** record describes intended behavior; it does not claim
that the feature is implemented. Current user guides remain the reference for
available behavior until the corresponding implementation is verified.

| ADR | Status | Scope |
| --- | --- | --- |
| [0001: One API execution path with SQLite for local development](0001-unified-api-storage-and-local-sqlite.md) | Accepted and implemented | Shared execution, API-owned local storage, SDK context dependency, and DuckDB removal. |

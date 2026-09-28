# Time-index data and update operations

Time-index reads resolve a visible active table, authorize storage access, and
apply the declared time and coordinate filters. The full observation grain has
time first. Exact coordinate lists and dimension filters have different meanings;
validate that filters use declared dimensions and typed values.

Supported actions include date-range reads, last observations, statistics, and
scoped tail deletion. Both direct table reads and reads through an update node
resolve the output table's grants. Client DataFrame reconstruction uses the table's
index and column dtype contract.

Update registration binds a configured producer hash to an output table. It is
idempotent for that identity and checks output edit permission. Dependency actions
connect producers or read-only table references. Dependency graph/priority reads
filter hidden nodes and re-check current access.

Execution actions start/end runs, patch details, record update statistics, and
handle batch state transitions. The current active run protects execution updates
against stale or mismatched run identities. Batch operations apply their own
atomicity and validation rules; do not infer them from individual PATCH behavior.

Chunk ingestion checks output edit rights, payload bounds, DataFrame/index types,
and storage capability before writing. Statistics are refreshed from accepted data
or physical state rather than trusting arbitrary caller-supplied progress.

Tail deletion uses an inclusive time cutoff with optional dimension or exact
coordinate scope. A missing cutoff requires explicit coordinate scope. It updates
statistics after physical execution. No completely unbounded delete is accepted
through this action.

Description/vector search and explicit search-index refresh are unavailable.
Column search works over visible catalog column metadata. See the generated
[HTTP reference](reference.md) and [capabilities](../reference/capabilities.md) for
exact paths and evidence classifications.

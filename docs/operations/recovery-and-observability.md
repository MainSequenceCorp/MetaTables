# Recovery, deletion, and observability

The catalog and physical table database have separate transactions. The API records
physical create/drop work in a durable journal with states `planned`, `running`,
`applied`, `failed`, and `reconciliation_required`.

A definite pre-effect failure can be retried through the operation's supported
path. If the physical commit result is uncertain, inspect the actual database and
journal before deciding whether the effect happened. The internal journal
repository has explicit reconciliation operations; there is no general public
reset command. Do not mark an operation successful merely to unblock a request.

## Managed migration failures

A migration can apply DDL while final catalog finalization fails. Inspect every
per-table finalization result, physical schema, provider identity, and registry
state. Reuse only a compatible registry resolved by physical identity. Preserve
Alembic's applied history; write new revisions for further changes.

The API logs each `finalize-managed` batch's phases: `physical inspection`,
`reconciling N tables (M with catalog writes)`, `commit and security refresh`, and
the total. An already-current run reads the catalog a fixed number of times per
batch, however many tables it holds, and writes nothing (`0 with catalog writes`).

The inspection runs before the catalog lock, so its time is not part of
`catalog_lock_hold_ms`. `N tables changed during their inspection` means another request
changed those tables' catalog entries meanwhile, and the batch inspected its tables again,
three times at most.

## Failed security check

The daily security check ([ADR 0023](../adr/api/0023-daily-security-check.md)) records
a failure on the Admin's Database permissions panel with an error code, and its Job run
fails. Nothing it changed is kept, and caller SQL keeps running with the grants it
found. Read the `check-security` Job run log for the cause, fix it in the database, then
**Run security check now**. `sql_principal_permission_drift` means a MetaTables role
owns an object or holds an elevated attribute; reassign that object or remove the
attribute, because the check never does it.

A check that passed can still list roles under `retired_roles.kept` in its record. Nobody
uses those roles any more, but an object in the database server depends on them, so the
check did not drop them. Reassign or drop that object; the next check drops the role. On
SQL Server a login that was still connected is listed too, and needs nothing from you. If
`retired_roles` has an `error`, the drop failed as a whole: the `check-security` Job run log
has the cause, and the next check tries again.

## Search does not work

Search and questions come from Auto Ontology, a second API in the same deployment. Nothing else
depends on it. The codes it answers and the errors of its Jobs are explained under
[Search with Auto Ontology](hosted-runtime.md#search-with-auto-ontology), and so is how to
[rebuild or remove it](hosted-runtime.md#back-up-rebuild-or-remove-it).

## Deletion

Ordinary delete requires edit access and respects table and inbound
reference protections. Alembic-managed tables reject ordinary deletion; the 409 names
the two ways to [retire one](../client/define-and-migrate-tables.md#retire-a-table),
a drop revision of its provider or the cascade override below. External
unregistration leaves the physical relation intact; owned managed storage is
dropped restrictively before catalog removal.

The ordinary delete API accepts compatibility switches such as
`override_protection` and `full_delete_selected`, but they do not bypass these
checks or enable cascading. Use the separate confirmed cascade action when a
reviewed destructive teardown is intended.

Cascade requires `confirm_cascade_delete=True`, edit access to every affected
catalog table, and explicit permission to include referencing table kinds.
Alembic-managed teardown additionally needs
`override_schema_management_protection=True`. Ordinary table protection remains
enforced. Edit access is required for all affected catalog tables.

Physical `DROP ... CASCADE` can remove dependent database objects that are not in
the catalog. Review the physical dependency graph and role privileges. Separate
DataSource groups can commit independently, so inspect uncertain or partial
outcomes rather than assuming catalog rollback restores physical objects.

## Logs and diagnostics

[ADR 0005](../adr/api/0005-run-logs-and-local-file-capture.md) accepts a shared
run-log contract with local JSONL file capture. The API serves a local runtime's log
files. A hosted run's lines stay in the platform's log store, and the Python client
and Admin read them from the platform with the reader's own access
([ADR 0035](../adr/api/0035-hosted-run-logs-are-read-from-the-platform.md)). See
[Run logs](run-logs.md) for capture prerequisites, query limits and availability.
Log bodies remain outside the catalog database.

Use request/resource UIDs, provider keys, update hashes, run UIDs, operation UIDs,
and safe error codes to correlate work. Never log connection responses, caller
assertions, migration passwords, or TLS keys. SDK logging/tracing integration is
optional behavior; catalog membership and storage authorization are not derived
from logging context.

The `metatables.bootstrap` logger records unexpected runtime database failures
(inspection, migration, registration and the Local selection file) with their
traceback, redacting passwords, tokens and connection-string credentials as run
logs do. The matching API error names only the exception type and, when the database
server answered, its SQLSTATE and message. See the
[deployment gate](hosted-runtime.md#deployment-gate).

### Follow a call into the API

A client call to the hosted API is a span of the caller's trace
([ADR 0033](../adr/client/0033-api-calls-join-the-callers-trace.md)). To follow one:

1. In the caller's logs (its Job run, release or Agent session), find the call's
   `dependency.call.completed` line, or `dependency.call.failed` when no answer came.
   `dependency_type` is `release`, `dependency_name` is the API release's uid, and
   `route`, `status_code`, `duration_ms` and `outcome` describe the call. Its
   `trace_id` and `span_id` name it.
2. Search the API release's logs for that `trace_id`, for example with
   `ResourceRelease.search_logs(organization_environment_uid=..., resource_release_uid=...,
   start_time=..., end_time=..., trace_id=...)`. The request's `http.request.completed`
   line, and any MetaTables error line it logged, carry the same `trace_id`.
3. The `data` field of `http.request.completed` says where the API spent the time:
   `thread_wait_ms`, `connection_wait_ms`, `db_ms`, `db_statements`, one `<phase>_ms`
   for each phase the route names, `commit_ms` when the request committed anything, and
   `catalog_lock_wait_ms` and `catalog_lock_hold_ms` when it took the catalog lock. An
   upload the database failed adds `write_failed_step`, `write_failed_cause` and
   `write_failed_database_code`; the client's `TransferWriteError` carries the `trace_id`.
   [Hosted runtime](hosted-runtime.md) explains each.

Each send is its own span, so a retried read has one line per attempt. Calls to a local
development API write no line and carry no trace context.

From a run, start with its `trace_id` in run history
([The trace that started a run](run-history.md#the-trace-that-started-a-run)).

Distinguish HTTP availability, catalog readiness, caller admission, source grants,
physical capabilities, and actual database connectivity when diagnosing failures.
The [testing guide](../contributing/testing.md) distinguishes isolated tests from
real SQLite/PostgreSQL execution and hosted verification.

## Data upload receipts

Retain receipts and their reserved keys indefinitely; do not purge them on table deletion or age. A crashed request can leave `running` after a physical commit. Inspect data through Main Sequence, then use the administrator reconciliation action with evidence, never elapsed time alone. Resolve `applied` without another write, or `not_applied` before explicitly retrying a failed chunk. Reconciliation fences older pending attempts; uncertain writes are never automatically replayed. Refresh statistics after confirming an applied outcome. See the [recovery procedure](../client/bounded-transfers.md#upload-and-recover).

The `metatables.client.transfer` logger records action, elapsed/queue time, and received/sent byte counts without payloads, SQL, or credentials. Correlate receipts using operation and chunk UUIDs. Measure database lock/fetch time and process RSS separately when diagnosing slow transfers; HTTP duration alone cannot identify the database bottleneck. No throughput claim is implied by the local tests.

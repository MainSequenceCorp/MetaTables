# Run logs

For a specific invocation, open **Runs**, choose its saved graph, then select an
updater node. That view reads the exact attempt's logs. Catalog graph history
survives log expiration; see [Run history and graphs](run-history.md).

MetaTables records each updater attempt in its catalog. Its logs remain separate:
local runtimes append JSON Lines files, and hosted runtimes use platform log
collection. The Python client and Admin read both through the MetaTables API.
Run success and failure come from catalog history, not from the presence of logs.

## Emitting records

Updaters use their existing `self.logger` or `mainsequence.logconf.logger`.
The runner binds `operation_uid` to the exact run UID and adds updater, output
table, configuration hash and dependency execution identities under
`data.metatables`. Existing structured fields are preserved. Tracing IDs retain
their tracing meaning. In run history, `execution_uid` is the shared execution UUID
and `trace_id` is the platform trace of the request that started the run
([ADR 0034](../adr/api/0034-runs-record-their-platform-trace.md)).

```python
from mainsequence.logconf import logger

# Inside the updater's calculation:
logger.info("prices.batch.completed", data={"rows_written": 120})
```

The SDK's logger is initialized if the application has not configured structlog.
Custom logging configuration must keep the SDK's stdlib logging path. The extra
local handler is installed for the run and removed after completion. Nested runs
restore the parent's context. Applications launching their own worker threads
must propagate context with `contextvars.copy_context().run`; separately launched
processes must create their own API run or explicitly carry the capture descriptor
and correlation context. Background work must finish within the run's lifetime.

Do not log passwords, credentials, raw caller assertions, connection responses or
other sensitive payloads. Local capture and API responses redact known sensitive
keys and credential patterns; this cannot identify arbitrary secrets embedded in
free text. A capture failure is reported separately and does not replace the
producer's result or exception.

## Local runtime

The active API binding chooses an adjacent directory named `<database-file>.logs`.
For `metatables.sqlite`, this is `metatables.sqlite.logs/`. Its ownership marker
binds it to the workspace and gives it a generation UID. Each run gets a directory,
and concurrent writers use distinct append-only segments. A small adjacent lock
file serializes rotation and destruction; no log-body SQL writes are made.

The client and API must share this filesystem location. A laptop pointing to a
hosted API does not select local capture. Local files survive restarts and runtime
switches. **Destroy local database** also removes that database's owned logs;
stale writers cannot recreate them. An ordinary updater/table deletion can leave
unreferenced files until retention cleanup; those logs are no longer API-readable.

| Limit | Behavior |
| --- | --- |
| Record | 64 KiB; larger records become an explicit truncation diagnostic |
| Segment | 1 MiB; each writer starts a new segment at the boundary |
| Store retention | Up to 256 segments / 256 MiB and seven days of file age |
| Cleanup | On segment creation, periodic active writes, and reads; no background service |
| Snapshot read | At most 16 MiB of local input, 10,000 matching rows and 8 MiB of response data |
| Page | Default 50 rows; maximum 500 |
| Snapshot lifetime | Ten minutes, up to 32 snapshots per API process; restart/eviction requires refresh |

Rotation/retention can remove part of an older run. The response reports partial
or expired availability. Readers ignore an unfinished active final line and
report damaged completed records. Abrupt process termination can lose buffered
records; these files are diagnostics, not transactional audit storage.

## Reading logs

Python resource methods use the same routes as Admin:

```python
from metatables import TableUpdateRun

run = TableUpdateRun.get(uid="00000000-0000-0000-0000-000000000001")
page = run.get_logs(level="error", limit=50)
for row in page.rows:
    print(row.timestamp, row.message)
if page.next_cursor:
    next_page = run.get_logs(level="error", limit=50, cursor=page.next_cursor)
```

`TimeIndexTableUpdate.get_logs()` selects up to the latest 20 overlapping runs.
The HTTP update route also accepts `run_uid` to select one attempt. The run route
is `/table-update-runs/{run_uid}/logs/`; the update route is
`/time-index-table-updates/{update_uid}/logs/`. The invocation route,
`/table-update-runs/{run_uid}/invocation-logs/`, reads every readable attempt of
that run's invocation in one time-ordered page, and its `run_uid` option narrows
the page to one of those attempts. Admin **Runs** uses it for the run timeline.

Supported query options are `level`, exact `event`, `limit`, `cursor`, and paired
`start_time`/`end_time` timestamps. The default window is the last seven days;
explicit windows must be positive and no longer than seven days. Unknown options,
free-text `search`, offset pagination and repeated query keys return 422. Level
and event filters apply before page limits.

Responses contain `rows`, `next_cursor`, `availability`, per-run `run_statuses`,
`truncated`, and the resolved time window. Each row has its run UID, timestamp,
level, event, message, source and structured context. A row that is a span also has
its span fields, described below. Empty matches are distinct
from `unavailable` capture, `expired` retention, `damaged` records, `partial`
coverage, a hosted Job run the API may not read (`access_required`,
[below](#the-api-reads-as-itself)) or a reader `error`. Truncation means a
read/run limit was reached; narrow the window or select one run to inspect more.

Continue with the same filters and page size. Cursors bind to the selected
runtime and runs and hold a stable snapshot; new events appear on refresh.
Expired snapshots or removed source segments return 410. Current table grants
are checked on every page, including after revocation. Run history remains
available via `/table-update-runs/?table_update_uid=...` even after log retention.

## Spans among the log rows

A span is the line a call writes when it ends. Each call the client sends to the
hosted API writes one, `dependency.call.completed` or `dependency.call.failed`
([ADR 0033](../adr/client/0033-api-calls-join-the-callers-trace.md)), and so does each
call the SDK sends to the platform. A span row carries these fields next to
`context`; on any other row they are null.

| Field | Meaning |
| --- | --- |
| `parent_span_id` | The span this one ran inside, 16 hexadecimal characters; null for a root |
| `duration_ms` | How long the call took, in milliseconds. The call started at `timestamp` minus this |
| `http_method`, `route` | The request. `route` is a template: identifiers are replaced by `{uid}` and it has no query string |
| `status_code` | The answer's HTTP status; null when the call got no answer |
| `outcome` | `success`, `rejected` or `failed` |
| `dependency_type`, `dependency_name` | What was called: `release` and the release's UID for the MetaTables API, `api` for the platform |

`trace_id` and `span_id` stay in `context`. Rows of one trace share `trace_id`, and
`parent_span_id` equal to another row's `span_id` nests a call under it. Runs of a
client older than ADR 0033 wrote no span lines.

## Hosted runtime

Hosted runs retain an opaque JobRun reference and read its logs through
`mainsequence-sdk`, with an exact `operation_uid` filter. The API performs at most
20 platform log-page reads per snapshot and reports truncation when more remain.
The platform controls workload visibility, collection and retention. MetaTables
neither opens cloud log stores directly nor stores hosted log bodies in its database.

### The API reads as itself

The API reads a Job run and its logs as its own workload User, whoever opens the
page. The platform shows a workload only the Job runs it was given. A run of a Job
the API was not given reports `access_required` and no rows, and Admin says so above
the log list.

Give the API's workload User one of these platform policies. It takes effect on the
next read; nothing is deployed.

| Policy | On | Covers |
| --- | --- | --- |
| `reader` | The application's branch | Every Job of the branch, including the node Jobs of [Job mode](../client/run-updaters-in-parallel.md) |
| `viewer` | One Job | That Job's runs and logs only |

A person who decides who has access to the application's branch attaches it, in the
platform's sharing dialog or with the SDK, from the application's checkout on that
Environment's branch:

```python
from mainsequence.client import CodeRepositoryBranch, ResourceRelease
from mainsequence.code_repository_context import get_code_repository_context
from metatables import resolve_api_endpoint

api = ResourceRelease.get_by_uid(resolve_api_endpoint().release_uid)
branch = CodeRepositoryBranch.get_by_uid(get_code_repository_context().code_repository_branch_uid)
held = branch.explain_access("code-repository-branches.read", principal_uid=api.workload_user_uid)
if not held.allowed:
    branch.attach_policy("reader", principal_type="user", principal_uid=api.workload_user_uid)
```

Each Environment has its own API and its own branch of the application, so the policy
is given once per Environment. It is the application owner's step: the platform's
declared access is written by the workload that reads, so an application cannot
declare it in its own workflow file. Whoever deploys the API can declare it instead,
as `access.branches` on the `metatables` resource of the API's workflow file with the
application's repository and `policy: reader`. A declared entry the platform cannot
grant stops that deployment of the API.

Use the published SDK 9.0.1 or newer with the generic
operation-filter change and the matching platform owner-log implementation.
SDK/provider query tests pass; live hosted collector verification remains a
separate deployment check. Existing runs without capture references, and laptop
processes with no platform collection/forwarding path, report unavailable logs.
No new authentication mode or application-specific platform endpoint is required.

Existing catalogs need system revision `0003_run_log_capture`
([catalog migrations](catalog-migrations.md)), which adds nullable run capture metadata. Logs never create a catalog logging table.
The architecture and verification boundaries are recorded in
[ADR 0005](../adr/api/0005-run-logs-and-local-file-capture.md).

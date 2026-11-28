# ADR 0034: A run records its execution id and the platform trace that started it

Status: Accepted.

Implementation status: implemented on development (API, client, system migration
`0020_run_trace_ids`). SQLite tested; no hosted run has recorded a trace yet.

Owner: MetaTables API. The client and the Admin change with it.

Related decisions: [ADR 0031](0031-several-updaters-one-invocation.md) (invocations),
[ADR 0032](../client/0032-updater-nodes-run-as-job-runs.md) (nodes in Job runs) and
[ADR 0033](../client/0033-api-calls-join-the-callers-trace.md) (client calls join the
caller's trace).

## Context

`update_run.trace_id` and `update_invocation.trace_id` held the runner's execution UUID.
It is one per execution of a graph, minted by the runner, and a node's start in Job
mode must carry it. Since the SDK's telemetry, every log line also has a top-level
`trace_id`: the platform trace, a different value. Two ids shared one name.

A run also had no link to what started it: a Markets request, a scheduled Job run, an
Agent turn or another updater. Captured run logs carry the platform trace, but only
when the run's logs were captured, only until they expire, and a log search cannot
list the runs one trace started.

The two ids cannot be one. The execution UUID is unique per execution and admits
nodes. A platform trace comes from the caller, and one trace can start several
executions.

## Decision

1. **The execution UUID is `execution_uid`.** System migration `0020_run_trace_ids`
   renames both columns. The API's requests and answers, the client's `TableUpdateRun`
   and `open_invocation`, the runner's `execution_uid` and the node Job's
   `--execution-uid` argument use the name. There is no alias for the old one.
2. **`trace_id` is the platform trace.** The migration adds `trace_id`
   (32 hexadecimal characters, indexed) to both tables. The API sets it from the trace
   of the request that starts a run or opens an invocation, so the client sends
   nothing new. Each node records the trace of its own start. History and runs
   against a local API have none. A historical run record that a client creates
   records none, because it ran in no trace the API saw.
3. **A run outside any trace opens one.** When the runner starts with no current
   trace, it makes one for the run. All its calls to the API share it, and so do the
   runs the API records for them. A run inside a Job run or a request keeps its
   caller's trace.
4. **Runs are found by trace.** `GET /table-update-runs/?trace_id=` and
   `GET /update-invocations/?trace_id=` list the runs and invocations of one trace.
   Invocation rows carry `trace_id`.

## Consequences

- The Admin shows an Execution column (`execution_uid`) and a Trace column
  (`trace_id`).
- The client and the API move together. A client older than this change sends
  `trace_id` with every run start and every invocation it opens, and those requests
  refuse unknown fields (HTTP 422). Every updater run of such a client fails, in process
  or in Job runs, until it moves to this release.
- After the platform's logs of a trace expire, its id stays on the run and only groups
  the runs one caller started.

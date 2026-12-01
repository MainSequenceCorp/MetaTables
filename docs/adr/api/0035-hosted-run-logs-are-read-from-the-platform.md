# ADR 0035: Hosted run logs are read from the platform, as the person asking

Status: Accepted (2026-11-29).

Implementation status: released in 0.1.91 (API, Python client) and in the Admin. The
Python client's hosted read ran against the development Environment on 2026-11-29. The
Admin's read needs the host to serve the Job run log route to embedded sites. The host
gained it on its development branch on 2026-11-30 (Command Center issue 91). No hosted
read has been watched in the Admin.

Owner: MetaTables API. The client and the Admin change with it.

Related decisions: amends [ADR 0005](0005-run-logs-and-local-file-capture.md) (run
logs). [ADR 0020](../agent/0020-analyst-reads-as-its-requester.md) applies the same
principle to the Analyst. [ADR 0032](../client/0032-updater-nodes-run-as-job-runs.md),
[ADR 0033](../client/0033-api-calls-join-the-callers-trace.md) and
[ADR 0034](0034-runs-record-their-platform-trace.md) define the Job runs, spans and
trace this ADR reads.

## Context

ADR 0005 made the hosted API the reader of a run's logs: it read the Job run and its
logs from the platform as its own workload User, and MetaTables table roles decided who
could ask. The platform shows a workload only the Job runs it was given, and the API
was given none, so every hosted read failed
([MetaTables#176](https://github.com/mainsequence-projects/MetaTables/issues/176)).

Releases 0.1.89 and 0.1.90 answered that by telling each application to give the API's
workload `reader` on its own branch. That was wrong and is withdrawn. It made the
central API depend on access from every application, and made every application
configure access for MetaTables.

The API cannot read as the person either. The platform accepts a request's caller
assertion only on the User and Team directory reads; a Job run read refuses it.

## Decision

1. **The dependency points one way.** An application depends on MetaTables. MetaTables
   never depends on an application. A MetaTables workload holds no platform policy on
   an application's branch, Jobs or releases, and no document, skill, workflow file or
   message asks an application to give one. What an application declares for its own
   workloads to reach the API, `reader` on the MetaTables branch, is the allowed
   direction and does not change.

2. **Hosted logs and spans are read from the platform by whoever asks.** The API does
   not read them.

   | Reader | How it reads | Whose access the platform checks |
   | --- | --- | --- |
   | Admin, embedded in Command Center | A platform request sent through the host | The signed-in person's |
   | Python client | The SDK's Job run log read | Its own session's: the person's, or its workload User's |
   | MetaTables API | Does not read | None |

3. **The API returns the reference, not the rows.** A run already carries its Job run
   (`log_capture.job_run_uid`), its own UID, which is the lines' `operation_uid`, and
   its `trace_id`. That is all a reader needs. The API's hosted log adapter is deleted.
   In a hosted runtime the log routes read nothing: they answer `availability:
   platform` for a run that has a Job run and `unavailable` for one that has none.

4. **The platform decides who reads.** A reader needs the platform's read on that
   Job's runs: `viewer` on the Job, `reader` on its branch, or a role that includes
   them. The application's owners give it, to people, through the platform's ordinary
   sharing. A reader the platform refuses gets `access_required`, which now means the
   reader's own access. The MetaTables role on the table is still needed to see the
   run and its reference.

5. **The local runtime does not change.** Local log files belong to the API's
   workspace, and the client and the Admin keep reading them through the API.

6. **The client keeps its contract.** `TableUpdateRun.get_logs()` and
   `TimeIndexTableUpdate.get_logs()` return the same page and the same rows, built by
   the same `log_row`, whichever runtime the run used. The API still selects the runs
   and names each one's Job run in `job_run_uids`. The reader then asks the platform
   for each run's lines, filtered by `operation_uid`, within the bounds of ADR 0005:
   at most 20 platform pages and 10,000 rows a read. Further pages come from the
   reader's own snapshot, with a cursor that starts with `platform:`.

## Consequences

- A person with a role on the table and no access to the application's Job sees the
  run, its graph and its times, without its logs. Logs can contain the data the Job
  processed, so the Job's own policy is the right gate.
- A run with no Job run, started from a laptop or inside a release, has no hosted
  logs, as before.
- The Admin opened as a direct link has no host to send through. It shows that the
  logs are read through Command Center.
- The Admin shows the rows as the platform returns them to that person. The API's
  redaction of known sensitive keys no longer sits in that path; the Python client
  still applies it in `log_row`.
- `access_required` leaves the API. The amendment of 2026-11-29 to ADR 0005, which had
  the API read as itself, is replaced by this ADR.

## Decided by the same rule, not here

- **Ending a run whose process stopped**
  ([MetaTables#175](https://github.com/mainsequence-projects/MetaTables/issues/175),
  part 2). The API cannot ask the platform whether an application's Job run is alive.
  The run that waits for the update can, and does:
  [ADR 0036](../client/0036-a-waiting-run-ends-a-holder-whose-job-run-stopped.md).
- **The API's own spans.** The database time of a request is in the logs of the API's
  own release. The API reading its own release is not access to an application, but it
  is not decided or tested.
- **Telemetry in the invocation timeline.** It builds on the reads of this ADR.

## The host serves the route since 2026-11-30

The host's list of platform routes for embedded sites held only the routes of Command
Center's own chat. It answered `not_allowed` for `GET /api/v1/job-runs/{uid}/logs/`,
and the Admin then said that Command Center does not serve Job run logs to it. Command
Center issue 91 asked for the route, and the host's development branch has it since
2026-11-30 (read from its code on 2026-12-01). A host released before that still
refuses it.

## Not verified

- No hosted read has gone through the Admin.
- A person who holds only `viewer` on a Job has not been tried. On 2026-11-29 the
  Python client read two runs of the development Environment through the deployed API:
  the API answered `platform` with each run's Job run, and the client read 23 and 13
  lines from the platform. That session belonged to an Organization admin.

## Verification

`tests/e2e/test_run_logs.py` covers, with a stand-in platform: a hosted API whose log
routes read nothing and name the Job run; the client's read for a run and for an
update; a refused Job run answering `access_required`, asked once per Job run; an
outage; a run with no Job run; paging from the client's snapshot; and the local runtime
unchanged. The Admin's `tests/platformLogs.test.mjs` covers the same for its read
through the host. After deploy, a person with `viewer` on a Job opens one of its runs in the
Admin and sees its lines, and a person without it sees the run and the refusal.

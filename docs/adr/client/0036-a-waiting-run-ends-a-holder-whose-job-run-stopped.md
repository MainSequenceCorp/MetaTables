# ADR 0036: A waiting run ends a holder whose Job run stopped

Status: Accepted (2026-12-01).

Implementation status: implemented on development (client runner, one field in the
API). Tested with a stand-in platform; no hosted Job run was stopped to try it.

Owner: MetaTables client, which owns the runner. The API gains one field.

Related decisions: [ADR 0035](../api/0035-hosted-run-logs-are-read-from-the-platform.md)
(the API reads no application's Job run; whoever asks reads the platform as itself),
[ADR 0032](0032-updater-nodes-run-as-job-runs.md) (the orchestrator already ends a
node whose Job run stopped) and
[ADR 0031](../api/0031-several-updaters-one-invocation.md) (invocations and node
states).

## Context

One run at a time holds an update. The run that holds it frees it when it reports its
end. A process that is killed reports nothing: memory exhaustion, a lost node, a
calculation that does not return to Python inside the 30 seconds the platform gives.
The update then stays held. Every later run waits 30 minutes for it and fails, until a
person ends the stuck run by hand
([MetaTables#175](https://github.com/mainsequence-projects/MetaTables/issues/175)).

The API cannot ask the platform whether the holder's Job run is alive. That read needs
access to an application's Job, and no MetaTables workload holds any (ADR 0035).

The run that waits can. It is a workload of the application, or a person, and the
platform answers it with its own access.

## Decision

1. **The waiting run asks the platform, as itself.** While a run waits for an update
   another run holds, it reads the holder's Job run every 30 seconds with its own SDK
   session. The holder names its Job run in `log_capture.job_run_uid`. The API makes
   no platform request.

2. **A holder whose Job run is over is ended as failed.** If the platform says the Job
   run is no longer `PENDING`, `QUEUED` or `RUNNING`, and the holder still has no end,
   the waiting run ends it with the existing `set-end-of-execution` and starts the
   update itself. The holder may have reported its end between the two reads, so the
   waiting run reads it once more first.

3. **Nobody gets a new right.** `set-end-of-execution` already ends any run of an
   update for whoever holds `tables.operate_updaters` on its table, and a run that
   starts an update holds it. The waiting run does what a person could do by hand.

4. **A holder with no Job run is not waited for.** A run started from a laptop or
   inside a release has no Job run, so nothing can tell whether its process is alive.
   The run that needs the update fails at once and names the holder. It does not end
   the holder, which may be alive. Until 2026-12-01 such a holder was waited for like
   any other, for 30 minutes.

5. **A Job run that cannot be read is waited for.** That is a holder whose Job run the
   platform does not show to the waiting run, and a platform that does not answer. The
   holder is a Job run, which the platform ends, so the wait ends as before, after
   30 minutes.

6. **The API records why.** `set-end-of-execution` takes `reason: process_stopped`,
   only with `error_on_update: true`. The node's reason in the graph is then
   `process_stopped` and not `calculation_failed`. The API also closes the
   invocation when it ran in the process that stopped, which is every run outside Job
   mode, because nothing is left to run its other nodes. In Job mode the orchestrator
   runs the invocation in another process, so the invocation stays open and the
   orchestrator settles it.

7. **A person can do the same from the Admin.** An unfinished run has an "End as
   failed" action. It sends the same request with the same reason, for whoever holds
   editor or owner on the updater's table. This is the way out for a run that no
   waiting run can judge.

## Who can judge a holder

A waiting run needs the platform's read on the holder's Job run.

| Who waits | Whose Job holds the update | Reads it |
| --- | --- | --- |
| The next run of the same Job | Its own Job | Yes. The platform gives a Job's workload User `viewer` on its own Job, with nothing declared. `mainsequence` 9.0.48 is the first SDK that names that access source, `own_workload` |
| The orchestrator of Job mode | The node Job it started | Yes, with the `runner` or `sized_runner` it declares |
| A Job of the same repository | Another Job of that repository | Only if the repository's workflow file gives it `viewer` on that Job |
| A person | Any Job | With `viewer` on the Job or `reader` on its branch |
| A Job of another application | That application's Job | No. Nothing asks for it: the holder's own next run ends it |

## Consequences

- The common case heals itself: the next scheduled run of a Job ends the stuck run of
  the same Job within about 30 seconds and runs.
- The statement in the run history page that no failure is detected automatically no
  longer holds for a run that has a Job run.
- A run with no Job run, started from a laptop or inside a release, is still ended by
  a person, from the Admin or from Python.
- Two runs outside Job runs that need the same update no longer queue. The second
  fails at once, naming the first, and is run again when the first has ended.
- A second run that waits for the same holder finds it ended as failed, and fails as
  it does for any failed holder. Only the run that ended the holder starts at once.
- The platform is asked at most once every 30 seconds for each wait.

## Not verified

- No hosted Job run was killed to watch the next run free its update. The platform's
  rule for a Job's own workload was read on development on 2026-12-01 with the
  platform's access check, not from inside a running Job.

## Verification

`tests/e2e/test_stopped_holder.py` covers, with a stand-in platform: a holder whose Job
run stopped, ended as failed with the reason and followed by the start; a live holder,
asked about once a period; a holder the platform does not show; a holder with no Job
run, which fails the run at once with no platform read, no sleep and no end; a holder that reported its end between the reads;
and an end another waiting run made first. For the API: the reason, the invocation
closed when it ran in the process that stopped, with or without a Job run, left open
in Job mode, and an ordinary failure unchanged. The Admin's tests cover the request
its action sends.

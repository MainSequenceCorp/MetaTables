# Development deployment failure, 2026-10-10

## Original failure (superseded by the successful retry below)

The failed development image was `b88697c3ac5cda4df950158f1407d3424ed1d311` (the post-release declaration of 0.1.33). It contains the migration fixes merged through PR #59. The deployment run `d2243dd1-a7ba-4166-acf3-ed05f3d8d197` failed, and the Analyst run `6715f3cb-e991-42cf-80d9-7036e0f661bb` was blocked with `workflow_prerequisite_failed`.

At the time, Kubernetes independently reported API revision `c7db3f76-5d8d-4d76-a749-f5a589210745-00022` Ready, receiving 100% of traffic. Both replicas had zero restarts. Those facts did not establish successful platform deployment or credential admission.

## Original exception

The existing deployment-worker log records a PostgreSQL deadlock at **13:53:19 UTC**, after Kubernetes recorded `RevisionReady` at **13:53:06 UTC**:

```text
psycopg2.errors.DeadlockDetected: deadlock detected
Process 2450593 waits for ShareLock on transaction 19721646; blocked by process 2450763.
Process 2450763 waits for AccessShareLock on tuple (1,6) of relation 113456 of database 5; blocked by process 2450836.
Process 2450836 waits for ShareLock on transaction 19721651; blocked by process 2450593.
CONTEXT: while locking tuple (5,6) in relation "pod_manager_knativeserviceruntime"
```

The failing live-code path is:

```text
resource_releases/auto_deploy.py:1468 _deploy_candidate
  -> models/pods_and_jobs.py:2712 finalize_runtime_deployment
  -> runtime/knative/services.py:807 upsert_knative_service_runtime_from_service_payload
  -> runtime/knative/services.py:585 _upsert_knative_service_runtime_aggregate
```

The finalizer holds its release transaction, saves its Job/release, and then acquires the `KnativeServiceRuntime` row lock. Runtime monitoring also updates this aggregate concurrently. The PostgreSQL report proves a three-process lock cycle; the retained application logs do not identify the SQL of the other two participants, so their exact roles must not be stated as proven. The deployment worker's live source files were copied read-only for analysis.

## Why the API returns credential errors

After the finalization transaction fails, `_mark_failed` invokes `ResourceReleaseRevisionService.mark_failed`, changing a pending candidate to `failed`. The desired candidate's credential validator accepts only a `pending` or `ready` revision. Its credential remains active, but its candidate revision is no longer exchangeable.

The platform authentication server logs at **13:53:24 UTC** and subsequently explicitly report:

```text
runtime_credential.exchange_failed
reason="['Desired runtime credential revision is not exchangeable.']"
status=active
runtime.auth.exchange.completed outcome=denied reason=binding_invalid
```

MetaTables consequently logs 401 errors while looking up its hosted Environment and Analyst. `/runtime-context/` can still return HTTP 200 with unavailable hosted metadata, so that response alone is not a healthy end-to-end check. Credential revocation was an initial hypothesis and is not the explanation supported by these logs.

## Migration timing is separate

Current development system migration Job `metatables-system-mi-run29-396d` succeeded with exit code 0 and `up_to_date`; its system Alembic revision stayed `0012_table_creator`. `deployment_migration` took **73.423 seconds**, including **56.600 seconds** of security-policy validation. Kubernetes Job duration was about **3 minutes 4 seconds**; the main container ran **83 seconds**, then its logger remained alive for about **93 seconds**. This verifies completion, not production zero-DML recording. Application-managed finalization calls subsequently completed with zero failures, but batches still took approximately 54–67 seconds for ten tables.

## Recommended platform remediation and acceptance checks

1. Establish and enforce one lock order across deployment finalization and runtime observation, including inherited runtime parent rows, the owning Job/release and revision/credential updates. Review model save hooks and FK checks, not only explicit `select_for_update` calls.
2. Retry the complete database finalization transaction after PostgreSQL deadlock (`40P01`), outside the aborted transaction, with bounded retries and backoff. Reuse the successful Kubernetes deployment result; do not repeat provider deployment on each database retry. Recheck current desired revision, run lease and artifact provenance on every attempt.
3. Preserve a coherent serving/active/candidate state if database finalization exhausts retries. A Ready provider revision must not be left serving all traffic while its required platform credential is rejected. Recover through the supported deployment flow; do not bypass credential validation or manually mark a failed candidate ready.
4. After the platform fix, verify the API deployment run is `succeeded`, the expected immutable image receives traffic, authenticated runtime lookups succeed, and the Analyst step also succeeds before considering development deployed or opening another PR to main.

No platform source or runtime state was modified, no deployment retry was submitted, and no PR was created during this investigation. Only existing logs and supported read APIs were used; no container/database test suite was started.

Local raw evidence is retained in `/private/tmp/metatables-platform-deploy-worker-clean.log`, `/private/tmp/metatables-platform-credential-server.log`, and `/private/tmp/metatables-failed-deploy-orchestrator.jsonl`. These temporary files may be removed by the operating system; the decisive excerpts are preserved here.

At the user's request, added this recurrence, the credential-failure consequence and proposed recovery/acceptance criteria to the existing matching platform backend issue [tdag-django #930](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/930#issuecomment-6098569168). A duplicate was not created; the issue was subsequently closed with the platform fix described below.

## Retry after the platform fix

Issue #930 was closed after platform commit `a73129d607c7cd70b94fc29991b4867a5ddd388e`; its resolution reports that the existing deployment workers were restarted with the fix.

At the user's request, fast-forwarded local development to `b88697c` and pushed empty retry commit `1f18a6d9e073cdda908c39fd2b183135dc2142ff` at approximately **15:25 UTC**. No application code changed and this investigation document was not staged. [Development publishing and package/static checks](https://github.com/mainsequence-projects/MetaTables/actions/runs/38063534414) succeeded.

The initial deployment status read failed with a transport timeout. Inspection found the existing local platform containers `tsorm_web_local`, `ngrok`, `tdag_redis`, `celery_tdag` and `celery_beat_tdag` all **Paused**. Their logs stopped before the push, no migration Job was present, and the development Knative Service still served previous revision `00022`. Approval was requested before changing their paused state.

## Successful retry after service resumption

The user authorized resumption of the paused platform services. Resumed the existing Redis, Django API and ngrok containers; the worker had already resumed. The platform stack was then recreated externally and all services were running. Pushed empty development retry commit **`d910d77472e6baea611bc8bb5883b36857f949d2`**; the platform accepted its webhook at **15:33:26 UTC** and fetched that exact commit. No application code changed. [Package/static checks and development publishing](https://github.com/mainsequence-projects/MetaTables/actions/runs/38064092161) succeeded.

Supported SDK `DeploymentRun.filter_admin(commit_sha=...)` reported:

| Target | Run UID | Final outcome | Finished UTC |
| --- | --- | --- | --- |
| Runtime image | `0efd8cdd-e3e0-43c6-af54-6370a01aa72c` | succeeded / ready | 15:39:06 |
| Migration image preparation | `66da1f60-6f39-4021-95f9-7f2f13dc40a3` | succeeded / runtime_image_ready | 15:39:18 |
| API | `f86456fe-40fe-4eeb-bcee-4022dc407147` | succeeded / deployed | 15:45:13 |
| Analyst | `345531a2-3775-445a-976a-6c84b1960f6e` | succeeded / deployed | 15:45:55 |

The actual migration Kubernetes Job **`metatables-system-mi-run30-341c`** completed successfully in **4m19s**, with zero restarts. Its main container ran **15:39:34–15:42:10 UTC**, exited **0**, and returned `up_to_date`. The script started at 15:39:36 and exited at 15:42:09 (~153s). The logger then deliberately drained for **90s**; this explains why Kubernetes job completion followed process completion.

Migration phase evidence:

| Phase | Seconds |
| --- | ---: |
| Candidate resolution | 3.669 |
| Bootstrap lock wait | 2.774 |
| Locked preflight | 3.911 |
| Catalog migrations including fresh schema validation | 3.280 |
| System schema validation (within catalog phase) | 1.581 |
| Security reconciliation | 135.056 |
| Security policy validation (within security phase) | 62.600 |
| Security roles/grants (within security phase) | 64.551 |
| Overall deployment_migration phase | 146.960 |

The log explicitly states **`System migrations unchanged; validated 1 heads without journal writes`**, following validation of 28 system tables. Security routines repair also ran (2.122s). Thus the unchanged system migration path is exercised and fast, but this run still spent most of its process time reconciling security. It was slower than the earlier 73.423s deployment_migration measurement; do not describe the whole migration step as now super fast. This run does not exercise or independently measure zero writes in application-managed catalog finalization.

Kubernetes API revision **`c7db3f76-5d8d-4d76-a749-f5a589210745-00023`** was Ready by **15:45:06 UTC**, with **100% traffic**, two Ready replicas, and zero restarts. Both API pods and the migration pod used immutable image:

```text
mainsequencepublicacr.azurecr.io/workload-default/code-repository-images/code_repository_branch-244/d910d77472e6-d5b68c629e8b90d3@sha256:002192986463360a11d4e1cc2f6408ca41519d08bed31d555eb4ec2dd1545c20
```

After readiness observations settled, the supported runtime-access probe reported **ready**, **can_request=true**, **routable**, and active platform revision UID `d2bbe1c0-dcc1-4ee8-9ffa-e797cbe7b9da`. Authenticated **`/runtime-context/` returned HTTP 200**, with hosted Environment **verified**, hosted Analyst **verified**, dialect `postgresql`, and **no data_source_error**. This verifies the credential-dependent lookups that failed after the original deadlock. The inspected worker logs during final activation contained no `deadlock` or `40P01` recurrence. This is evidence for this successful run, not a guarantee against all future concurrency failures.

Raw timing evidence is retained in `/private/tmp/metatables-retry-migration.log`, and worker evidence in `/private/tmp/metatables-retry-final-worker.log`. These temporary files may be removed by the operating system. This document remains untracked; no new PR or local container/database test suite was created.

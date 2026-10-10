# Markets migrations and MetaTables deployment investigation

Recorded: 2026-10-10. User-facing times below use Europe/Vienna (UTC+02:00 on this date). Raw Kubernetes and application log timestamps use UTC where explicitly labeled.

This is an untracked investigation note for returning to the work. It records code analysis and read-only Kubernetes observations, not an implemented fix. No deployment, restart, resource adjustment, or database test was performed.

## Findings to carry forward

1. MetaTables API pods pass their configured health checks once started. We verified ongoing successful HTTP readiness probes, not just the `Running` phase.
2. Startup is slow: four observed pods took about 88–102 seconds from `runtime.started` to `runtime.ready`, before scheduling and image-pull delays. MetaTables discovery defaults to a 30-second polling budget. A cold or replacement API can take longer than the client allows.
3. Kubernetes scheduling uses resource requests and per-node pod slots. Allocating CPU/RAM to a workload does not mean an existing node has those resources unreserved. The latest Markets job waited for a newly provisioned node to become Ready.
4. Node consolidation is aggressive: the default node pool allows consolidation of occupied, underutilized nodes with `consolidateAfter: 0s`. It evicted the running Markets migration job and repeatedly evicted MetaTables API pods.
5. The latest retained Markets migration job eventually succeeded. Its approximately 15-minute job duration included scheduling, image downloads, eviction, and replacement; it was not 15 minutes of proven SQL migration work.
6. Separately, MetaTables finalization rewrites unchanged catalog projections. The existing batching improvements reduce inspection calls but do not remove these writes. This is tracked in MetaTables issue [#54](https://github.com/mainsequence-projects/MetaTables/issues/54).
7. These concerns belong in MetaTables and platform orchestration. Markets should declare its models/provider, invoke the standard migration interface, and adopt a released compatible client. It should not implement MetaTables discovery, inspection, or catalog reconciliation optimizations itself.

## Scope and evidence limits

- Kubernetes context: `aks-mainsequence-public`.
- API namespace: `fapi`. Migration-job namespace: `job-runner`.
- Kubernetes inspection was requested explicitly, superseding the earlier code-only scope. Logs and events were read directly from Kubernetes rather than through Django.
- The supplied discovery traceback had no timestamp, release UID, or environment UID. It cannot be conclusively matched to the retained job described below.
- Completed/evicted job pods had already been deleted. An attempt to read the original Markets pod logs returned `NotFound`; retained Job status and events were available.
- Live capacity and readiness snapshots changed during investigation as nodes and pods were replaced. Current capacity is not a reconstruction of every node's reservations at the original failure time.
- No container suite, database-matrix tests, or runtime tests were run.

## Application migration path: what code showed

Markets repository inspected:

`/Users/jose/mainsequence-dev/main-sequence-workbench/projects/mainsequencemarkets-fc293183-14af-4322-bd9d-5c0f91caecca`

- `jobs/migrate_markets.py` calls `upgrade_application("msm_migrations:migration")` once.
- `src/msm_migrations/registry.py` combines models from Markets, Portfolios, and Pricing into one provider, deduplicating models. These are not three separately invoked migration histories in the inspected entry point.
- The inspected revision `src/msm_migrations/versions/mainsequence_markets/0018_initial_schema.py` has `down_revision = None` and represents a squash of revisions 0001–0017. Static AST analysis counted 62 `create_table` calls and 146 `create_index` calls. These are definitions in the revision, not evidence those statements execute every deployment.
- `.mainsequence/workflows/ms-markets-api.yaml` runs image build, then the migration Job, then API deployment. The migration Job is invoked on each deployment, with a 1,800-second deadline. Alembic's version state determines whether revision upgrades are needed.
- At the earlier inspection, Markets requirements and `uv.lock` pinned `mainsequence-metatable==0.1.29`, with `mainsequence==9.0.19`. Its installed MetaTables code matched the supplied traceback. Recheck these pins when resuming; they may have changed since this investigation.

The important distinction is that no pending Alembic revision does not imply no MetaTables preparation/finalization work. The older client still checked each model's table presence before/after, prepared managed entries, obtained credentials, and finalized present tables in sequential batches of ten. Server-side schema inspection and catalog reconciliation can therefore dominate an unchanged deployment.

## Existing batching changes and remaining unchanged-write issue

At the earlier code review, local commit `09bc0ff3b2dc83f3abd6c7e69a482158bfb2f994`, "Batch migration schema inspections and document shared adoption," introduced batching improvements. The preceding inspected commit was `4a186404f77c347a812e09966192380093525406`, "Reject hosted readiness when runtime database bootstrap fails." These describe the versions reviewed then; do not assume the checkout or remote branches still point to them.

The batching changes move source resolution and physical schema inspection to a per-batch operation, and use table inventories per schema instead of individual presence queries per model. Both the client package used by Markets and the shared hosted API must contain the relevant changes. Markets does not need custom batching code.

The remaining finalizer behavior, observed in `src/metatables/api/app/routes/managed_finalize.py`, is:

1. Acquire the catalog mutation lock.
2. Perform authorization and fresh physical schema inspection/reconciliation.
3. Build the reconciled contract and resolve foreign-key targets.
4. Delete column, index, and foreign-key projection records.
5. Rebuild projections, even when the effective contract and metadata are unchanged.

At the reviewed local version, the unconditional deletes were around lines 236–238, and materialization around line 267. The lock was acquired around line 134. PostgreSQL catalog mutation serialization uses the singleton `metatables.sql_security_state` row (`id = 1`) with `FOR UPDATE`; concurrent mutations can wait for that lock.

Other reviewed details:

- Older source resolution could fetch a hosted Secret separately for each table; older PostgreSQL inspection ran four metadata queries per table.
- Database connections are pooled. Per-table work does not necessarily create a new physical connection, but leasing/session validation and reset still carry overhead.
- `src/metatables/api/backend/persistence/projections.py` materializes the projection records.
- Timescale hypertable handling checks extension, existing hypertable, and ownership. Actual conversion is conditional; do not describe every finalization as recreating a hypertable.

Issue [MetaTables #54 — Avoid unchanged catalog projection rewrites during managed migration finalization](https://github.com/mainsequence-projects/MetaTables/issues/54) was opened with source evidence. Its intended behavior is:

- Keep fresh permission, physical table existence, and drift validation.
- Compare the validated contract and catalog metadata before rewriting projections.
- Perform no projection DML for healthy unchanged tables.
- Apply semantic changes even when the Alembic revision is unchanged.
- Repair missing/damaged projections and handle mixed changed/unchanged batches correctly.
- Keep the optimization inside MetaTables, without a Markets-specific opt-in.
- Verify with focused non-container tests that record SQL/DML, rather than starting the database matrix.

## Supplied discovery failure

The traceback ended with:

```text
upgrade_application
  -> run_migration
  -> prepared_migration
  -> get_runtime_context
  -> RuntimeResource.build_session
  -> resolve_api_endpoint
  -> _discover
  -> _release_access

metatables.endpoint.ApiResolutionError:
MetaTables deployment did not become available before the discovery timeout.
```

This fails while establishing the runtime/API endpoint, before the application migration is prepared or Alembic upgrade execution begins in that attempt.

In the reviewed `src/metatables/endpoint.py`:

- `_release_access(..., timeout=30.0)` sets a 30-second polling deadline.
- Each `release.resolve_runtime_access(...)` request gets a separate 20-second timeout.
- `TransportError` is caught, retained as a cause, and followed by up to a one-second pause before retrying within the remaining polling budget.
- An admission state of `waking` is polled using `retry_after_ms`, defaulting to 250 milliseconds.
- Success requires admission state `ready`, `can_request`, and routing state `routable`.
- The deadline is checked before starting another request. It does not interrupt an already-started 20-second request. For example, 20 seconds + a one-second pause + another 20-second request can exceed 30 seconds overall.
- The migration timeout argument does not propagate into the initial runtime-context discovery in this path. The Job's 1,800-second deadline is also a separate limit.

The traceback alone does not distinguish prolonged `waking` from repeated transport failures. This discovery path had already found a matching visible MetaTables release; missing/duplicate release discovery would produce different errors.

The inspected Main Sequence SDK also has a runtime-access waiting helper, with a longer default budget and transient-state handling. Evaluate its contract before implementing another independent waiting loop.

## MetaTables API identities observed

The development/main association below is based on image branch/commit evidence observed during the inspection.

| Deployment | Resource release / Kubernetes service | Observed current revision | Image commit | Environment UID |
|---|---|---|---|---|
| Development | `c7db3f76-5d8d-4d76-a749-f5a589210745` | `00017` | `e00dbb26766c` | `58218213-5e4e-43de-a5bd-6757f4e1c8f6` |
| Main | `d105a3eb-82ac-4c00-85fb-fcc9c9024e65` | `00006` | `f2d054a60e46` | `18595d12-f92a-4960-84cd-0c6798a1ad25` |

Both application logs identified `factory_path: api.metatables.main:app`.

## API startup timing from pod logs

The following timestamps are UTC. Add two hours for Vienna.

| Pod suffix | Deployment | `runtime.started` | `runtime.ready` | Elapsed |
|---|---|---|---|---|
| `5cddh5l99` | Development `00017` | 08:17:30 | 08:18:58 | ~88 seconds |
| `5cddnk7bw` | Development `00017` | 08:22:57 | 08:24:29 | ~92 seconds |
| `77f4qq7fj` | Main `00006` | 08:16:06 | 08:17:40 | ~94 seconds |
| `77f4pglld` | Main `00006` | 08:22:52 | 08:24:35 | ~102 seconds |

Example development pod `c7db3f76-5d8d-4d76-a749-f5a589210745-00017-deployment-5cddh5l99`:

```text
08:15:51 UTC  Pod created
08:16:55 UTC  Pod scheduled
08:17:03 UTC  Image pull started
08:17:27 UTC  Image pulled (~24 seconds)
08:17:28 UTC  Application container started
08:17:30 UTC  runtime.started
08:17:52 UTC  Alembic Context impl PostgresqlImpl
08:18:25 UTC  Alembic Context impl PostgresqlImpl again
08:18:58 UTC  runtime.ready
08:19:00 UTC  Pod Ready
```

That is approximately three minutes from pod creation to readiness. Kubernetes recorded startup probes failing with connection refused and queue readiness probes returning 503 during startup. These events do not by themselves imply a persistent crash.

The inspected startup code performs schema inspection twice:

- `src/metatables/api/app/runtime.py`: `initialize_runtime()` calls `bootstrap.configure(candidate, None)`.
- `src/metatables/api/app/bootstrap.py`: `configure()` invokes `inspect()` with schema validation enabled by default.
- `src/metatables/api/app/main.py`: the lifespan then calls `bootstrap.activate(..., persist=False)` when ready.
- `src/metatables/api/app/bootstrap.py`: `activate()` begins with another `inspect()`.

The two Alembic context messages are consistent with this path. Existing logs do not time each bootstrap phase, so we cannot attribute all 88–102 seconds specifically to schema validation or prove which individual query is slow. Hugging Face download activity in the inspected log began after `runtime.ready`, so it does not explain that startup interval.

Additional request timings observed on that development pod after startup:

| Route | HTTP status | Total duration | Recorded DB time |
|---|---|---|---|
| `/runtime-context/` | 200 | ~11.0 seconds | ~0.78 seconds |
| `/namespaces/` | 200 | ~0.95 seconds | ~0.65 seconds |
| `/meta-tables/` | 200 | ~4.37 seconds | ~2.45 seconds |
| `/caller/` | 200 | ~14.5 seconds | 0 |

These indicate additional latency outside recorded DB work. They do not prove the source of that latency. Connection-count logs showed approximately 10–14 connections against a configured maximum of 100, which did not indicate obvious connection-count exhaustion in that snapshot.

## Health verification and its limits

At the final readiness snapshot, both deployments had two Ready pods and zero container restarts:

- Development: `...-5cddbthtp` and `...-5cddwmctm`.
- Main: `...-77f4qq7fj` and `...-77f46hcz2`.

The application has a startup HTTP probe on `/ms-health-deployment`, port 8000, with a two-second period and 60-failure threshold. Knative's queue-proxy has a readiness probe every five seconds; its `SERVING_READINESS_PROBE` configuration targets `http://127.0.0.1:8000/ms-health-deployment` with a three-second timeout. No separate application liveness probe was present in the inspected spec.

Kubelet `/metrics/probes` counters were read twice for the established pods:

| Pod | Successful readiness probes | Failed readiness probes |
|---|---|---|
| Development `...-5cddbthtp` | 120 → 126 | 15 → 15 |
| Main `...-77f4qq7fj` | 259 → 264 | 16 → 16 |

The successful counters increased without new failures. Startup had already succeeded. Historical startup failures were 39 and 44 respectively; those counters did not grow either.

This verifies ongoing configured HTTP health checks from within the cluster. It does not prove Markets' credential admission, release discovery, or end-to-end migration access.

Manual probe attempts and limitations:

- `kubectl exec` was rejected by `ValidatingAdmissionPolicy ms-runtime-fapi-interactive`: "Interactive access requires explicit break-glass; caller: masterclient." No break-glass action or policy change was attempted.
- Knative status hostnames of the form `<release>.fapi.mainsequence-public.main-sequence.app` did not resolve from the workstation.
- Read-only pod HTTP proxy GETs through the Kubernetes API returned proxy-network 504 errors for existing pods. Other selected pods had been evicted and returned `NotFound`. These proxy errors are not proof the application health endpoint failed.
- Sending the Knative status hostname to the public FastAPI gateway IP returned nginx 404. Read-only gateway configuration showed its intended external hostnames are `<release>.fapi.main-sequence.app`, `<release>.fapi-dev.main-sequence.app`, or `<release>.fapi-development.main-sequence.app`, and normal requests pass admission. No unauthenticated gateway response was treated as proof of pod health.
- We ultimately used live kubelet probe counters and exact Knative probe configuration as the health evidence. No commands were executed inside an API pod.

## Markets migration Job: retained status and timeline

Job: `job-runner/ms-markets-migrations-run15-6b25`.

Observed image: Markets branch 247, commit prefix `c99d3ce197e1`.

Job configuration:

```yaml
main_container:
  requests:
    cpu: "1"
    memory: 1Gi
  limits:
    cpu: "1"
    memory: 1Gi
logger_container:
  resources: {}
backoffLimit: 0
activeDeadlineSeconds: 1800
ttlSecondsAfterFinished: 1500
```

No node selector, affinity, or custom tolerations were present. There were no init containers. No disruption-protection annotation was present in the inspected Job template.

Timeline in Vienna time:

| Time | Event |
|---|---|
| 09:56:17 | Job and first pod `ms-markets-migrations-run15-6b25-k7s7h` created |
| 09:56:17 | Scheduler: `0/3 nodes are available: 1 Too many pods, 3 Insufficient cpu` |
| 09:56:22 | Autoscaling node claim `default-srxgm` reported Launched |
| 09:58:24 | New node appeared, initially not ready/eligible |
| 09:58:46 | Node `aks-default-srxgm` became Ready; job pod scheduled immediately |
| 09:58:50–09:59:44 | Application image pull (~54 seconds) |
| 09:59:45 | Migration container started |
| 10:04:45 | Node marked for two-node consolidation; reported savings `$0.01` |
| 10:06:39 | Node disrupted as Underutilized; running job pod evicted |
| 10:06:49 | Replacement pod `ms-markets-migrations-run15-6b25-mx988` created/scheduled |
| 10:07:00–10:08:17 | Application image pull (~77 seconds) |
| 10:08:20 | Replacement migration container started |
| 10:11:15 | Job marked Complete, `succeeded: 1` |

The job duration was 14 minutes 58 seconds. The replacement container-to-Job-completion interval was about 2 minutes 55 seconds; this is an upper-level runtime interval, not a SQL-only measurement. The first pod's logs are unavailable, so we cannot state whether it had completed any migration work before eviction.

`backoffLimit: 0` does not contradict the observed replacement after infrastructure disruption. Do not label the replacement an application-error retry without logs showing such an error.

## Why scheduling reported insufficient CPU/pod capacity

Kubernetes schedules against requested resources, node allocatable capacity, placement constraints, and pod slots. Low CPU utilization or spare RAM does not automatically make a node eligible. A one-CPU job needs a node with at least one full CPU unreserved plus sufficient memory and a pod slot. CPU fragments on separate nodes cannot be combined for one pod.

The current snapshot, taken later than the job's original scheduling failure, illustrates this distinction:

| Node | Allocatable CPU | CPU requested by existing pods | Unreserved CPU | Active pod count / limit |
|---|---|---|---|---|
| `aks-default-lh6cg` | 3.86 | 2.732 | 1.128 | 26/30 |
| `aks-default-vfrwl` | 1.90 | 1.689 | 0.211 | 13/30 |
| `aks-default-xr86f` | 3.86 | 2.714 | 1.146 | 14/30 |
| `aks-system-10828782-vmss000000` | 3.86 | 3.621 | 0.239 | 30/30 |

Actual CPU usage from `kubectl top nodes` at that point was only approximately 2–9%. The two nodes with less than one CPU unreserved could not admit this job even though actual usage was low. The system node was also at its 30-pod cap. Other nodes had space at that later snapshot, so do not reuse the table as exact historical evidence for 09:56.

The decisive historical evidence is that the scheduler rejected all three existing nodes, autoscaling launched a node, and the job scheduled when that node became Ready about two and a half minutes later. Allocating enough resources to the Job did not provide pre-existing cluster headroom.

The specific original scheduler message cited CPU and pod slots, not memory. Later API rollout events also included insufficient memory in some scheduling attempts; keep those distinct.

## Consolidation configuration and recurring API churn

Observed `NodePool/default` configuration:

```yaml
disruption:
  consolidationPolicy: WhenEmptyOrUnderutilized
  consolidateAfter: 0s
  budgets:
    - nodes: 30%
limits: null
```

The separate `system-surge` pool also had `consolidateAfter: 0s` and `WhenEmptyOrUnderutilized`, with a 10% budget and no nodes in the inspected snapshot. The default pool permits amd64 Linux, on-demand Azure D-family instances. The inspected pools had no explicit `spec.limits` cap; this does not establish the absence of Azure quota or other external limits.

Observed API pod evictions were explicitly reported as `Evicted pod: Underutilized`, not OOM kills or application crashes. Eviction waves included:

- 10:18:40 Vienna
- 10:22:10 Vienna
- 10:27:51 Vienna
- 10:30:05–10:30:06 Vienna
- 10:36:05 Vienna

New pods repeatedly incurred image pulls and slow bootstrap. Both services configured `minScale: 2`, `maxScale: 10`. This maintained desired replicas but did not prevent their eviction or guarantee both were Ready throughout replacement. We observed periods with one established Ready pod and one starting replacement; these events alone do not establish a complete service outage.

The migration node's retained event was particularly explicit:

```text
Consolidation candidate: replace: [aks-default-srxgm]
(part of 2-node consolidation) (savings: $0.01)
```

The event does not specify a billing period for that savings value. Preserve the reported value without claiming it is an hourly or total saving.

## Follow-up work, ownership, and useful logging

### Follow-up: where consolidation is configured

Additional read-only inspection on 2026-10-10 located the exact live configuration at the cluster-scoped Kubernetes resource `karpenter.sh/v1`, `NodePool/default`, under `spec.disruption`. Read it with `kubectl get nodepool default -o yaml` using the intended context.

Ownership evidence from resource metadata:

- Helm release annotation: `meta.helm.sh/release-name: aks-managed-karpenter-overlay`.
- Helm release namespace annotation: `meta.helm.sh/release-namespace: kube-system`.
- Managed-field owner for `budgets`, `consolidateAfter`, and `consolidationPolicy`: `helm-controller`, recorded 2026-07-11T20:13:07Z.
- Flux-related labels reference `karpenter-overlay-main-adapter-helmrelease`. This cluster does not expose a `HelmRelease` resource type, so the upstream chart/reconciliation configuration could not be read through that CRD.
- No matching consolidation manifest was found in the searched local project repositories. The verified owner is the AKS-managed Helm overlay; no human author or Git source was identified.

Azure inspection resolved the actual AKS resource name as `mainsequence-public-aks-automatic`, in resource group `mainsequence-public`, with node resource group `mainsequence-public-aks-automatic-nodes`. The kubectl context is named `aks-mainsequence-public`; context names and Azure resource names differ. The Azure CLI response did not expose a `nodeProvisioningProfile` value, so do not infer its exact mode from the cluster's name alone.

`az aks show` returned one fixed `system` pool with `count: 1`, `vmSize: Standard_D4s_v3`, `maxPods: 30`, and `enableAutoScaling: false`. It also returned an `aksmanagedap` pool in `Machines` mode without a conventional VM size/count/minimum in that response. Combined with the live Karpenter NodePools/NodeClaims, this distinguishes the fixed system capacity from dynamically provisioned application nodes; no ready application-node minimum was established by these responses.

Setting meanings:

- `WhenEmptyOrUnderutilized`: occupied nodes may be removed/replaced when Karpenter finds a less expensive placement. It is not limited to empty nodes, and underutilization does not mean an application is unhealthy.
- `consolidateAfter: 0s`: no configured consolidation stabilization delay. Other eligibility, scheduling, and safety checks still apply; it does not mean every node is terminated instantly.
- `nodes: 30%`: an always-active concurrency ceiling for voluntary disruption, not spare capacity, a CPU-utilization target, or an eviction frequency. Percentage budgets round up: with three eligible pool nodes the starting ceiling is one; with four it is two, before subtracting nodes already deleting or NotReady. This makes percentages relatively permissive in small pools.

The three infrastructure proposals apply at different layers: ready-node headroom is a cluster capacity/scaling policy; consolidation controls are `NodePool.spec.disruption`; migration-job protection belongs on the generated Job's `spec.template.metadata.annotations`, for example the supported `karpenter.sh/do-not-disrupt` control. The platform's Job generator was not located in the inspected checkouts, so a source filename for that change is not yet verified. Do not invent a Markets workflow field or move platform-owned behavior into Markets.

References: [AKS default NodePools](https://learn.microsoft.com/en-us/azure/aks/node-auto-provisioning-node-pools), [AKS disruption policies](https://learn.microsoft.com/en-us/azure/aks/node-auto-provisioning-disruption), and [Karpenter consolidation and budget semantics](https://karpenter.sh/docs/concepts/disruption/). A persistent change should account for the verified managed owner; no live patch was applied.

### MetaTables discovery/runtime

- Make discovery waiting compatible with observed cold/replacement startup, using the platform SDK's supported waiting semantics where appropriate.
- Preserve a bounded deadline while distinguishing the per-request transport timeout from the overall readiness budget.
- Expose the last admission/routing state and underlying transport cause in the terminal error.
- Record each discovery attempt's elapsed time, request duration, release/environment UID, admission state, routing state, phase/notice, wake-operation status, retry delay, and cause class. Do not log tokens, caller assertions, credentials, or Secret values.
- Time bootstrap stages separately: runtime source resolution, connection acquisition, schema/version inspection, registration validation, activation, and reader initialization.
- Review duplicate full schema validation during startup. Preserve meaningful fresh validation rather than blindly bypassing health checks.
- Review request time outside recorded DB work, especially `/caller/` and `/runtime-context/`.

### MetaTables finalization

- Implement issue #54's unchanged-contract/metadata comparison after fresh authorization and physical validation.
- Keep physical drift, missing-table, permission, and projection-repair behavior correct.
- Ship the relevant API/client changes and adopt the released compatible package in Markets through normal dependency updates.

### Platform orchestration / infrastructure

- User-stated platform expectation: submitted jobs with declared resources should retain execution continuity until completion, failure, explicit cancellation, or configured timeout. The platform does not offer users an explicit preemptible execution mode, so silently restarting a job for cost consolidation is inconsistent with that expectation. Preserve this as a design requirement when choosing the fix.
- Kubernetes copied the resource specification into the replacement Job pod; interruption of the running process was the failure of continuity. CPU/memory requests alone do not provide protection against voluntary eviction.
- A global `spec.disruption.budgets: [{nodes: "0"}]` is a possible containment proposal, not an applied change. It blocks voluntary NodePool disruption, including empty-node cleanup and drift, while leaving demand-driven node provisioning possible. It does not prevent every forceful failure/disruption. Review the resulting capacity cost and maintenance handling before treating this as the permanent policy.
- The installed NodePool CRD supports budget reasons `Underutilized`, `Empty`, and `Drifted`. A zero budget restricted to `Underutilized` can block the observed cost-driven occupied-node replacement while retaining other policies. Protecting all platform-generated jobs from voluntary eviction is still necessary if their execution contract also excludes drift-based interruption. Preemptible behavior should require explicit user opt-in if introduced later.
- Evaluate maintaining enough ready-node headroom for deployment jobs and rollout overlap.
- Evaluate less aggressive consolidation settings appropriate to slow-starting API workloads.
- Protect running migration jobs from voluntary consolidation where supported. Karpenter's `karpenter.sh/do-not-disrupt` annotation is a potential mechanism; evaluate its limitations and platform policy before implementation. It does not protect against every forceful disruption.
- Review the 30-pod node cap and system/DaemonSet overhead when selecting node sizes and rollout capacity.
- Do not assume that increasing job CPU/RAM requests fixes scheduling latency: larger requests can require more capacity before scheduling.

### Evidence needed to correlate the original traceback

- Failed attempt timestamp, deployment/job run identity, environment UID, and discovered MetaTables release UID.
- Retained migration logs including chained transport exceptions and discovery states.
- MetaTables API revision/pod startup and admission state during the same interval.
- If historical logs are unavailable, reproduce once with improved bounded discovery/bootstrap logging before assigning the exact original cause.

## Follow-up on 2026-10-10: infrastructure issue and MetaTables fix design

Infrastructure issue created at the user's explicit request: [infrastructure #52 — Prevent cost-driven eviction of running jobs](https://github.com/Main-Sequence-Server-Side/infrastructure/issues/52). Its scope is `workload-plane / Azure / mainsequence-public`. It includes the Job/node timeline, managed NodePool ownership, API churn, resource-request evidence, the default non-preemptible execution expectation, and scoped acceptance criteria. No infrastructure change was applied.

The infrastructure repository was located through the desktop project inventory at `/Users/jose/code/infrastructure`, with remote `Main-Sequence-Server-Side/infrastructure`. Its `AGENTS.md` requires a plane/deployment scope block for every issue, which was included. Source entry points now located include `workload_plane/azure/tenants/mainsequence-public/configurations/config.hcl` and `workload_plane/azure/modules/aks-cluster-automatic/main.tf`. There is no explicit consolidation override in the searched local source. Its module README states the legacy "Automatic" name refers to Base/Standard AKS with managed NAP, not the separate AKS Automatic SKU. Earlier Azure evidence dated 2026-10-03 records NAP mode/default pools Auto. This clarifies the earlier ownership investigation without treating a later CLI null field as proof NAP is disabled.

The following are implementation proposals, not completed changes.

### 1. Fix readiness discovery and missing timeout propagation first

Verified code: `src/metatables/endpoint.py::_release_access` has a fixed 30-second default waiting budget and separate 20-second request timeouts. `src/metatables/migrations/runner.py::prepared_migration` calls `get_runtime_context()` without forwarding `timeout`; `src/metatables/runtime_context.py::get_runtime_context` has no timeout parameter and its `make_request` call does not set `time_out`. The migration's existing timeout is passed only into later registry/preparation/connection/finalization requests.

Proposed design:

- Give readiness waiting a documented MetaTables-owned budget appropriate to cold startup, separate from a single HTTP request timeout. The SDK already exposes a 600-second default wait budget; evaluate using the platform-supported waiting contract rather than requiring consuming applications to implement discovery loops.
- Preserve the existing HTTP timeout meaning. Forward it to the runtime-context HTTP request; do not silently redefine a per-request timeout as a full Alembic wall-clock deadline.
- Establish readiness settings before the initial `build_session()` triggers discovery, and propagate them through nested endpoint scopes. Keep one selected release pinned for the operation.
- Keep exact Environment/release ownership checks, target UID/kind verification, usable URL/access validation, and fail-fast handling of terminal admission states.
- Respect server retry hints, preserve bounded retry of transient transport failures, and include safe last-state/phase/notice/operation/cause diagnostics on exhaustion.
- Readiness checks used during credential refresh must also honor the caller's remaining budget. `transport.py::ApiLoaders.refresh_headers` calls the same `_release_access` helper; simply enlarging its default could cause a short data request to wait much longer during refresh.
- The inspected SDK `ResourceRelease.wait_for_runtime_access` does not catch `TransportError`, whereas MetaTables' current loop does. It also returns on `can_request` without all MetaTables target/routing checks. Reuse requires preserving those behaviors; a blind substitution would be a regression.

Focused verification proposal: fake-clock readiness beyond 30 seconds then success; bounded never-ready/transient transport failure; terminal denial without prolonged retries; safe diagnostic contents; timeout forwarding into the first runtime-context call; concurrent resolution and pinned-target behavior; no regression of credential-refresh budgets. These can be checked without containers or deployment.

### 2. Validate the startup database once per startup sequence

Verified path: `initialize_runtime -> bootstrap.configure -> inspect(validate_schema=True)`, then the FastAPI lifespan calls `bootstrap.activate -> inspect(validate_schema=True)` again. Current system-schema reflection is already batched by `_SchemaInspection` in `catalog_schema.py`; do not characterize this reviewed version as universally doing per-table reflection.

Proposed design: combine validation and activation, or pass a narrowly scoped validation result into a private startup activation path. Reuse is allowed only for the same bootstrap candidate, engine/binding, and startup sequence. Public/manual activation, configuration changes, migrations, and later startup must validate freshly. Keep missing schema, unknown/pending revision, incompatible registration, and credential failures blocking usable readiness; retain the recent hosted-unavailable startup failure behavior.

The measured 88–102 seconds covers whole initialization. Do not promise removing the duplicate cuts that number in half: Secret resolution, connection setup, registration checks, and reader initialization have not been separately timed. Add/use phase timings and ensure relevant INFO records actually reach hosted logs; the existing schema validator already logs a total duration, while `configure_logging` is primarily an error/warning fallback.

Focused verification proposal: healthy startup performs one full schema validation; changed candidate/manual activation performs a fresh check; drift, missing table, unknown revision, and credential failures do not activate the runtime.

### 3. Reduce migration runtime-context work

New code evidence: `routes/runtime_context.py::runtime_context` synchronously loads cached environment metadata, cached Analyst-agent metadata, and `bootstrap.descriptor()`. The latter calls `migration_descriptor()`, which opens a DB connection to read live system Alembic heads. The migration runner primarily needs the effective DataSource, dialect/default schema, and admission context; UI/agent discovery metadata adds unrelated work to this initialization request.

Proposed design: provide a compatible minimal runtime/storage response for client initialization, leaving richer UI/admin metadata on its explicit path. Preserve fresh effective DataSource and authorization facts; do not introduce a process-global runtime-context cache that can retain a stale source or caller. Time environment lookup, agent lookup, head inspection, credential/admission work, and source metadata separately before assigning the observed latency to any one of them.

This is a confirmed call-path inefficiency and a plausible contributor to the observed 11-second `/runtime-context/` response. The existing request timings do not prove which of those calls consumed the time.

### 4. Implement unchanged finalization behavior (MetaTables #54)

After fresh permission/existence/drift checks and contract reconciliation, compare normalized contract semantics, projection contents, and relevant table/time-index metadata. Equality of Alembic heads alone is insufficient. A matching healthy table must not delete/reinsert projections; equal stored contract with damaged projections still needs repair. New semantic metadata or physical changes must still apply.

Correct source locations: `api/app/routes/managed_finalize.py`, `api/backend/operations/finalize_managed.py`, and `api/backend/persistence/projections.py` under `src/metatables/`. The projection materializer is in `backend/persistence`, not directly in `backend`.

Do not simply move physical inspection outside the catalog mutation lock without a consistency/revalidation design. First remove proven unnecessary writes while preserving catalog concurrency guarantees. Proposed SQL-recording checks cover unchanged zero-DML projection behavior, changed metadata with equal Alembic revision, damaged-projection repair, missing storage, denied permission, and mixed batches. No tests have been run or implementation performed for these proposals.

Suggested implementation order: discovery/budget propagation and diagnostics, startup duplicate validation, unchanged finalization, then targeted runtime-context latency reduction based on phase timings. Client release adoption in Markets and the shared API deployment remain ordinary rollout responsibilities; no Markets-specific reconciliation code is needed.

## References and commands for resuming

Primary documentation:

- [Kubernetes resource requests and scheduling](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)
- [Kubernetes node allocatable resources](https://kubernetes.io/docs/tasks/administer-cluster/reserve-compute-resources/)
- [Karpenter disruption and consolidation](https://karpenter.sh/v1.0/concepts/disruption/)
- [MetaTables issue #54](https://github.com/mainsequence-projects/MetaTables/issues/54)
- [Infrastructure issue #52](https://github.com/Main-Sequence-Server-Side/infrastructure/issues/52)

Read-only command entry points (names may have expired):

```sh
kubectl config current-context
kubectl get pods -n fapi -o wide
kubectl get ksvc -n fapi
kubectl get jobs,pods -n job-runner -o wide
kubectl get events -n job-runner -o json
kubectl get events -n fapi -o json
kubectl get nodes -o json
kubectl top nodes
kubectl get nodepools -o json
kubectl logs -n fapi <current-pod> -c app --timestamps --tail=1000
kubectl get --raw /api/v1/nodes/<node-name>/proxy/metrics/probes
```

Inspect/filter outputs before sharing: do not dump pod environment values, Kubernetes Secrets, assertions, or credentials. Capacity calculations must include container requests, effective init/sidecar requests, and pod overhead. Keep current snapshots separate from historical event evidence.

## MetaTables startup/discovery issue opened on 2026-10-10

At the user's request, opened [MetaTables issue #55: Fix migration readiness timeout and duplicate API startup validation](https://github.com/mainsequence-projects/MetaTables/issues/55). The issue includes the four observed startup intervals, immutable source links at development commit `e00dbb26766c0064a224c1cd6cb43019ef56557f`, missing migration timeout propagation, duplicate startup inspection, evidence limitations, and proposed readiness/validation/diagnostic changes with focused verification criteria. Its proposed initial migration readiness budget is 300 seconds, distinct from individual request timeouts. Implementation has not started. MetaTables issue #54 was checked during creation and is now closed; issue #55 addresses a separate path.

No infrastructure settings, migration code, or dependency pins were changed during the original investigation. The GitHub issues were created at the user's explicit request. This note was originally kept untracked; the user's subsequent request to commit everything includes it.

## Implementation follow-up on 2026-10-10

Startup/discovery issue #55 was implemented in commit `ced8464abaf8c51ebdd0616b3363181fec993d3c`. The subsequent conditional-finalization change keeps fresh admission, physical inspection, FK/owner checks, Timescale conversion checks and runtime security-policy reconciliation, but compares persisted projections and assigns only changed metadata fields. Unchanged projection UUIDs are preserved; damaged scalar/fragment, missing/extra and self-reference key projections are repaired. Equal JSON permission manifests no longer produce redundant security-state updates.

ADR 0013 contains the dated reconciliation amendment and diagram. Focused verification passed 55 non-container tests covering unchanged SQL-recorded writes, physical drift, failed-finalization retry, projection repair, metadata/revision changes, security-policy refresh and existing migration lifecycle behavior. The real SQLite runtime test recorded zero catalog DML for a healthy unchanged upgrade while a new trigger was still detected as a write-safety change. Lint and diff checks passed. Hosted elapsed-time improvement has not been measured; infrastructure disruption settings and dependency pins were not changed by this implementation.

# Migrate in the deployment workflow

An application's tables must match the code that serves them. Apply application
migrations to a hosted runtime the same way MetaTables applies its own system
migrations: a Job in the deployment workflow runs them from the candidate image
before anything that uses the tables rolls out. See
[catalog migrations](../operations/catalog-migrations.md) for the API's own
`migrate-system` Job.

## Recommended workflow

1. **Develop locally.** Author the revision and apply it to verified local SQLite
   with `metatables --local migrations upgrade`. See
   [Managed tables and migrations](define-and-migrate-tables.md) and
   [Local storage](local-storage.md).
2. **Commit the revision with the code that needs it.** Applied revisions are
   immutable; every later schema change is a new revision.
3. **Give the Job access.** Before the first push to each Environment, create the
   application's namespace; once the workload Users exist, grant them their roles
   ([below](#give-the-job-access)). Any person can; no Organization admin is needed.
4. **Deploy.** The application's workflow runs its migration Job from the
   candidate image, then deploys the resources that read or write the tables.

Hosted runtimes are migrated only by step 4. Do not run `metatables migrations
upgrade` or `downgrade` against a hosted API from a developer machine or agent
session. Do not migrate at application startup either: several pods would race,
and a failure would not stop the rollout.

## Migration timings

At INFO level, `metatables.migrations.runner` logs preparation, database setup,
table-presence checks before and after Alembic, Alembic execution, catalog
finalization and total duration. The API logs physical inspection and total time
for each finalization batch. Use these to distinguish database work from platform
scheduling and workflow coordination.

An already-current database still reconciles the provider's catalog contracts.
Checks use fresh table inventories and batched physical reflection; an unchanged
revision does not skip missing-table checks, permissions or metadata refresh.
Each finalization batch carries current authored descriptions, labels and column
descriptions/labels/logical names. Non-empty values refresh existing bindings
without a new revision; empty or absent values preserve catalog metadata, as in
registration. Physical shape always comes from fresh database inspection. The
next equal-valued upgrade skips catalog writes. This metadata payload requires
the corresponding API update as well as the updated client.
PostgreSQL batches metadata queries by schema; other dialects use SQLAlchemy's
bulk reflection and its supported fallbacks. Caches do not survive the request.
Client improvements require updating the application's installed MetaTables package
and rebuilding its image; API improvements require deploying the shared API.
Applications and libraries continue to use `from metatables import upgrade_application`;
batching is automatic in this shared path, with no new import or opt-in flag.
After updating the installed package, refresh its agent guidance with
`metatables copy-metatables-skills --path /path/to/application`. This copies the
matching migration skill and its guide snapshots; importing Python code does not
update a project's copied skills.

## Declare the migration Job

Add one Job script that applies every provider the application owns, in
dependency order:

```python
"""Main Sequence Job: apply the ledger migrations before the application rolls out."""

from metatables import upgrade_application

for provider in ("ledger.migrations:migration",):
    result = upgrade_application(provider)
    state = "migrated" if result["migrated"] else "already current"
    print(f"{provider}: {result['revision']} ({state}) on {result['data_source_uid']}", flush=True)
```

Gate the deployments on it in `.mainsequence/workflows/<application>.yaml`:

```yaml
api_version: "3.0.0"
name: ledger
resources:
  - key: ledger-api
    kind: fastapi
    spec:
      source_path: api/main.py
      automatic_deployment: true
      automatic_redeployment:
        enabled: true
  - key: migrate-ledger
    kind: job
    spec:
      name: Ledger migrations
      execution_path: jobs/migrate_ledger.py
      automatic_redeployment:
        enabled: true

execution:
  steps:
    image:
      prepare_image: ledger-api
    migrate:
      run_job: migrate-ledger
      image_from: image
      needs: [image]
    deploy_api:
      deploy: ledger-api
      image_from: image
      needs: [migrate]
```

Give every other deployed resource that reads or writes the tables, such as a
`harness_agent`, its own deploy step with `needs: [migrate]`. Validate the file
against the branch's workflow template before committing it.

## Give the Job access

The Job runs as its own workload User. Workloads never create namespaces, never grant
roles, and create tables only inside a namespace where they hold `editor`
([ADR 0024](../adr/api/0024-namespace-and-table-access-roles.md)). So a person sets up
the application's access, once per Environment, and no Organization admin is needed.
Do it in this order:

1. **Before the first push, create the namespace.** Any person admitted to the
   Environment can, in that Environment's MetaTables: with **Create namespace** on the
   deployed Admin's Namespaces page, or with `Namespace.create("ledger")` from your own
   session connected to that Environment
   ([installation and connection](installation-and-connection.md)). You become its
   `owner`. A name that is already taken is refused with its owners, when you can see
   them; ask one of them for access instead.
2. **Push the workflow file.** Applying it creates the Job, the FastAPI release and
   their workload Users before any step runs. The first migration can run before
   step 3 and stop with `namespace_access_required`; that is expected.
3. **Grant the workloads their roles.** On the namespace's **Access** panel, find each
   workload by its Job or release name and grant the migration Job `editor` and every
   resource that only reads and writes rows, such as the FastAPI release, `data_writer`.
   From Python, pass each resource's `workload_user_uid`, which the Main Sequence SDK
   returns on the Job and the ResourceRelease.
4. **Re-run the migration Job** if step 2's run was refused, or deploy again. It creates
   the application's tables in the namespace; the tables need no grants of their own.

Repeat steps 1, 3 and 4 in every Environment, each done by someone the platform admits
to that Environment: each Environment has its own MetaTables and its own workload Users.

```python
from metatables import Namespace

ledger = Namespace.create("ledger")                       # step 1: you become its owner
ledger.grant_role(migration_job_workload_user_uid, "editor")   # step 3
ledger.grant_role(api_workload_user_uid, "data_writer")
```

**Optionally, a Team.** Grant the roles to a Team you belong to instead of to the
workload Users, and add the workload Users to that Team: any person can create a Team
and, as its owner, add workloads they can view. A recreated Job or release then needs
only Team membership, not a new grant. One Team can hold the roles in every Environment:
Teams are Organization-wide, and a workload reaches only its own Environment's
MetaTables. People in the Team receive the same roles, so leave it once the workloads
are in if you should not hold them yourself; you stay the namespace's owner.

**Namespaces created before roles.** A namespace from before ADR 0024 has no owner: its
former Writers hold `editor`. An Organization admin grants someone `owner` on it once;
from then on that owner manages it.

One namespace per application is the recommended layout, not a rule; see
[Namespaces and applications](../security/ownership-and-sharing.md#namespaces-and-applications).

The Job also needs the platform's `reader` policy on the MetaTables branch, which
gives it `viewer` on the branch's `metatables` release, to discover the API. Declare it
on the Job (workflow API `3.0.0`):

```yaml
  - key: migrate-ledger
    kind: job
    spec:
      name: Ledger migrations
      execution_path: jobs/migrate_ledger.py
    access:
      branches:
        - repository: MetaTables
          policy: reader
```

`upgrade_application()` waits up to five minutes for the API to wake or finish
replacing its pods before it fails with `ApiResolutionError`; other client calls
wait 30 seconds. Within the same budget, the runtime-context request is retried
while the API answers 502, 503 or 504, for example while it cannot yet verify
callers; the final error keeps the API's last detail.

Team membership takes effect on the workload's next request, in the catalog and in
the database.

### When registration is refused

- **`namespace_not_found`**: the namespace does not exist in this Environment. Create
  it (step 1) and grant the roles (step 3).
- **`namespace_access_required`**: the namespace exists, but the `caller_user_uid` the
  error names lacks `tables.create` on it. The error lists the namespace's owners when
  the caller can see the namespace; one of them grants it `editor` (step 3). Expected
  on a new application's first run.
- **`namespace_required`**: a workload tried to create a table outside any namespace.
  Set the table's namespace.
- **`table_not_editable`**: the table already exists and the caller lacks
  `tables.update` on it. An owner of the table or its namespace grants `editor`.

After the grant, re-run the Job (step 4). Do not run the Job as an Organization admin
or change physical names to get around a refusal.

## What the Job guarantees

- It runs on every deployment. A database already at head is left unchanged and
  reports `already current`.
- An exception fails the Job and blocks the rollout; the previous release keeps
  serving. Fix the revision and deploy again. If DDL committed but finalization
  failed, follow [Evolve and recover](define-and-migrate-tables.md#evolve-and-recover)
  before retrying.
- The Job finds the Environment's MetaTables API the same way any client does
  ([installation and connection](installation-and-connection.md)). That API must
  be deployed with its system migrations applied; otherwise the Job fails. Its
  workload User needs `editor`, directly or through a Team, on every namespace the
  provider creates tables in.

## Keep each release compatible with the previous one

The Job runs before the rollout, so the previous release serves against the new
schema while the rollout proceeds, and keeps doing so if it fails. Write
revisions that the deployed release can still use: add tables, and nullable or
defaulted columns, first; drop or rename in a later release, once no deployed
code uses the old shape.

Redeploying an older image does not roll back the schema. A hosted `downgrade` is
a separate, explicitly requested operation, never a deployment step.

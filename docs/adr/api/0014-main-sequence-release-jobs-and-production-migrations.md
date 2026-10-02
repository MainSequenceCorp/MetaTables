# ADR 0014: System migrations in the deployment workflow

Date: 2026-10-02

Status: Accepted. Implemented on `development`; hosted verification pending.

Owners: MetaTables API. Main Sequence owns Job execution, images, deployment and
platform authentication.

Related: [ADR 0001: Runtime storage and bootstrap](0001-unified-api-storage-and-local-sqlite.md),
[ADR 0008: Database workflows and recovery](0008-mysql-mssql-table-workflows.md) and
[ADR 0013: Application-owned migrations](0013-application-owned-migrations.md).

## Context

Main Sequence deploys the hosted API from `.mainsequence/workflows/metatables-api.yaml`.
Settings runs system migrations inside the running API, and that API can only
apply the revisions it ships. A release's new revisions must be applied before
its API serves.

## Decision

The deployment workflow upgrades the runtime from the candidate image before the
rollout:

```text
candidate image -> migrate-system Job -> API deployment
```

A failed upgrade blocks the rollout.

The Job, `jobs/migrate_system.py`, runs `metatables runtime upgrade`:

1. Find the Environment's MetaTables API the same way the client does.
2. Read `GET /runtime-context/` as an organization admin. For admins,
   `bootstrap.candidate` is the Settings DataSource's public configuration with
   its Secret references; the Secrets are resolved through the SDK.
3. Apply this package's system migrations through the shared bootstrap operation:
   backend lock, progress recovery, runtime registration, access setup and
   verification. A runtime already at the current revision is left untouched.

The command acts only on an active runtime. With no API deployment or no active
runtime yet, it succeeds without DDL. The Environment's DataSource is set
through the deployed API, so if it is set the command migrates when necessary;
if it is not, it skips migrations and the API deploys. An API release that the
workflow created but has never deployed counts as no API deployment, so the
first run deploys the API. A non-admin identity or an unreadable
context fails before DDL. When it registers the runtime DataSource, it records
the Job identity's user UID as the creator.

Settings' **Run MetaTables migrations** and `metatables runtime initialize` keep
initializing a newly selected DataSource: the API serving them is the deployed
revision and runs its own migrations, so there is no version skew. API startup
stays inspection-only.

Both targets declare `automatic_redeployment` with `tag_regex: null`, so every
eligible commit runs the graph. Package publication stays in GitHub Actions.

The upgrade owns only `metatables.api.backend.migrations` and
`metatables_catalog_version`. Application providers keep their own histories
under ADR 0013.

## Consequences

- The previous API keeps serving during the upgrade, so each schema change must
  stay compatible with the previous release. Coordination with its writes is not
  defined yet.
- An upgrade followed by a failed deployment leaves the database upgraded. There
  is no automatic downgrade.
- The workflow runs only when the platform receives the branch's commit.
  Verification in a hosted Environment is pending.

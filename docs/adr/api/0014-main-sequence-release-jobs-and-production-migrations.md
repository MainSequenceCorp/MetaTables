# ADR 0014: Main Sequence release Jobs and production migrations

Date: 2026-10-02

Status: Accepted.

Implementation status: Implemented on `development`; hosted verification pending.
The deployment workflow runs `metatables runtime upgrade` before the API rollout
and `jobs/release_package.py` after it. The GitHub publishers are removed;
`checks.yml` and `docs.yml` remain.

Owners: MetaTables API and repository release tooling. Main Sequence owns Job
execution, image handling, deployment and platform authentication.

Related project decisions: [ADR 0001: Runtime storage and bootstrap](0001-unified-api-storage-and-local-sqlite.md),
[ADR 0003: Client endpoint resolution](../client/0003-api-endpoint-resolution.md),
[ADR 0008: Database workflows and recovery](0008-mysql-mssql-table-workflows.md),
[ADR 0009: Credential storage](0009-shared-credential-store.md), and
[ADR 0013: Application-owned migrations](0013-application-owned-migrations.md).

## Context and current behavior

MetaTables already declares its FastAPI deployment in
`.mainsequence/workflows/metatables-api.yaml`. Main Sequence builds and deploys
its runtime image. The declaration currently contains no Jobs or execution
dependencies. This decision reuses that deployment lifecycle.

Before this decision, GitHub workflows performed the release work:

| Workflow | Former responsibility |
| --- | --- |
| `checks.yml` | Lockfile validation, Ruff, strict MkDocs build, wheel/sdist creation, distribution-source verification and Twine metadata checks. Runs for PRs and is reused by the publishers. |
| `publish-dev-to-pypi.yml` | Run checks, derive `X.Y.Z.devN` from the GitHub run number, build and verify that version, then publish it to PyPI. |
| `publish-to-pypi.yml` | Run checks and publish the declared stable version. Its Job named `deploy` publishes to PyPI; it does not deploy the API. After upload, create the GitHub tag/release, publish documentation and prepare the next development version. |
| `docs.yml` | Build MkDocs and publish through GitHub Pages using its Actions artifact and identity mechanisms. |

Package publication did not wait for API deployment, and system migrations
were not a deployment prerequisite. Settings executes the packaged migration
history in the running API process, whose installed revision can differ from the
candidate being deployed.

The goal is to move release execution into ordinary Main Sequence Jobs and run
production system migrations before the new API revision is activated. Existing
branch protection and PR approval remain in place.

## Decision

### Execution ownership and order

Two repository Python entrypoints run as Jobs: `jobs/migrate_system.py`, which
runs `metatables runtime upgrade`, and `jobs/release_package.py`.

The proposed application order is:

```text
System migration Job -> existing API deployment -> package release Job
```

The migration Job must succeed before the dependent API deployment proceeds.
The package release Job waits for successful deployment of that exact commit.
Publication after deployment is a deliberate change from the current independent
GitHub publisher. A failed migration blocks rollout; a failed deployment blocks
publication. Local development retains its explicit Settings migration operation.

Main Sequence continues to own image construction, verification and rollout.
The workflow's `prepare_image`/`image_from` dependency references bind these
operations to its existing candidate image. They do not introduce a MetaTables
image-build Job or a second deployment pipeline. Jobs must use the frozen
candidate revision, not fetch a newer branch head or install the newest package
from PyPI at execution time.

Keep the existing workflow file, FastAPI resource key and
`api/metatables/main.py` source path stable during the initial transition. The
client reads the packaged workflow to discover its API name. Workflow file paths
and resource keys also identify existing declarations; moving them requires
explicit reconciliation, not copying declarations and assuming old resources
disappear.

Use explicit, consistent promotion policies for participating Jobs and the API.
For deployment on eligible synchronized commits, declare enabled redeployment
with `tag_regex: null`. The release tag created after publication cannot also
be a prerequisite for that same pipeline. Retain platform admission and
Environment ownership; a workflow declaration does not authorize another target.

### Move existing release work, retain the necessary GitHub work

| Responsibility | Execution owner |
| --- | --- |
| Required PR package, lint and documentation checks | GitHub `checks.yml`. |
| Existing post-merge release checks | Shared repository command logic invoked by the package release Job. |
| Version selection, wheel/sdist build, distribution verification and PyPI upload | Package release Job. |
| Stable GitHub tag/release and next development version | Stable-release mode of the same package release Job, through authorized GitHub operations. |
| System migrations before rollout | System migration Job using the shared MetaTables bootstrap service. |
| API image and deployment lifecycle | Existing Main Sequence deployment services. |
| Documentation build and GitHub Pages publication | `docs.yml`, triggered by the GitHub release for the released commit. |

Keep package build, package validation and upload in one Job. The files checked
are the files uploaded, and the selected version remains a local value. This
avoids adding artifact transfer or workflow-output expressions merely to replace
GitHub's `needs.deploy.outputs.version`. The release Job includes the existing
checks; this decision adds no separate preflight or smoke-test Job.

Share release command implementations between PR checks and Jobs instead of
maintaining divergent copies. Jobs need the complete repository source and
locked build tools, including the required `dev`/`docs` extras. The installed
client package alone cannot supply all inputs to the repository's distribution
checks and bundled resources.

The release entrypoint selects its channel from verified runtime repository and
Environment context: stable for production `main`, development for the configured
`development` branch, and refusal for unsupported contexts. Stable-only GitHub
follow-up operations belong to that entrypoint's explicit stable mode. Do not
invent a workflow `if` field or pass credentials and versions through unsupported
step outputs.

### Publishing identity and credentials

Direct Job publication uses a project-scoped PyPI token obtained through the
existing SDK Secret service. Provisioning the token, granting runtime access and
rotation are deployment prerequisites. A supported workload identity may replace
the token after that integration is verified; GitHub's current OIDC identity is
not automatically available inside a Main Sequence Job.

GitHub release creation and version preparation likewise require an authorized
repository credential. The current `${{ github.token }}` is not a Job input.
Use the immutable released commit when tagging and a fresh, concurrency-checked
development revision when preparing the next version. Preserve branch protections
and any required PR path. These operations must not overwrite concurrent work.

Resolve credentials at execution through supported SDK interfaces. Workflow
`env_vars` contains non-secret configuration; it neither resolves a Secret by
matching its name nor accepts an invented Secret-reference field. Do not persist
token values in Git, package metadata, release evidence or command arguments.

The current [PyPI trusted-publisher contract](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)
binds publication to a configured supported identity. GitHub Pages also requires
a [GitHub Actions OIDC token for its deployment operation](https://docs.github.com/en/rest/pages/pages#create-a-github-pages-deployment).
For that reason, the documentation workflow stays on GitHub. It runs when the
release Job publishes the GitHub release, so it builds the released commit.
Documentation success is not part of release success. Hosting or
artifact-delivery changes are separate decisions.

### Version identity and partial publication

Keep the existing package naming contract: `pyproject.toml` declares the intended
final `X.Y.Z`; development publication temporarily builds `X.Y.Z.devN`; stable
publication uses `X.Y.Z`. PyPI checks prevent reuse and do not choose a different
final version on behalf of the author.

Before moving development publication, define a durable, monotonically increasing
serial allocation for `N`. Allocate once for a release intent and retain the
selected version during recovery. Neither a random Job UID nor recomputing the
next available number on every attempt replaces `GITHUB_RUN_NUMBER` safely.
The allocation mechanism remains an open decision below.

Record enough non-secret evidence to correlate the source commit, package version,
distribution filenames and digests, Job execution, upload results and GitHub
follow-up results. The release Job must distinguish:

1. No upload: build, validate and publish the selected version.
2. Matching completed or partial publication: reconcile uploaded files against
   retained evidence, then complete only proven missing work.
3. Conflicting or uncertain publication: stop with an actionable outcome. Do not
   overwrite a version, silently choose another version, or treat every existing
   filename as success.

The current version script rejects already-published versions. It therefore
needs a separate reconciliation path before a release Job can resume after a
successful upload and failed tagging or version preparation. A newly rebuilt
archive is not assumed byte-identical to the original. The evidence and artifact
retention mechanism must be decided before claiming resumable partial uploads.

Workflow recovery is not automatic replay of failed user scripts. Later source
commits can supersede work that has not started, while launched Jobs may finish.
Do not promise one PyPI publication per merge merely because a workflow exists.
Define release admission and recovery explicitly before removing the current
publishers. Keeping related release effects within one Job reduces dependency
handoffs; it does not make PyPI and GitHub changes atomic.

### Production system migration execution

Extract a shared, request-independent operation from the existing bootstrap
implementation. The migration Job and local Settings flow call that operation.
Preserve its complete behavior:

1. Resolve and validate the selected runtime binding and authorized credentials.
2. Acquire the selected backend's bootstrap lock and inspect schema/history.
3. Apply the candidate image's packaged system revisions through existing
   migration connections and durable bootstrap recovery.
4. Register or verify the same runtime DataSource and initialize required
   database access controls.
5. Verify the target schema, revision and registration before reporting success.

A bare Alembic invocation is insufficient because it omits registration and access
initialization. Calling the old API's migration endpoint is also insufficient:
it cannot execute revisions absent from that API's installed code.

The operation is the `metatables runtime upgrade` command; `jobs/migrate_system.py`
only runs it. The command reads the database from the Settings DataSource through
its Environment: it finds the Environment's MetaTables API the same way the client
does and calls `GET /runtime-context/` as an organization admin. For admins,
`bootstrap.candidate` holds the selected DataSource's public configuration and
Secret references, which the command resolves through the SDK. It acts only on an
active runtime (`bootstrap.active`). With no API deployment or no active runtime
yet, it succeeds without DDL. A non-admin identity or an unreadable context fails
before DDL. The replacement API opens the same Settings DataSource.

The Job runs as an organization-admin identity; `/runtime-context/` withholds the
DataSource configuration from anyone else. When the Job registers the runtime
DataSource, it records that identity's user UID as the creator.

API startup remains inspection-only. Settings' **Run MetaTables migrations** and
`metatables runtime initialize` keep initializing a newly selected DataSource: the
API serving them is the deployed revision and runs its own migrations, so there
is no version skew. `metatables runtime upgrade` only upgrades the active runtime
before a new revision rolls out.

The bootstrap lock serializes migration runners, not every request in every API
replica. Define admission/draining or verified schema compatibility while the old
API remains live. `min_scale: 1` does not establish a single-replica guarantee.
A successful migration followed by failed deployment leaves the database changed.
The current exact-revision checks can prevent an older image from reopening an
upgraded database. Record compatibility, maintenance and recovery requirements
for each schema rollout; neither automatic downgrade nor successful image rollback
is implied.

This operation owns only `metatables.api.backend.migrations` and
`metatables_catalog_version`. Application providers retain their independent
histories and client execution under ADR 0013. The package release Job does not
migrate consuming applications or reinterpret ordinary client source selection.

## Implementation decisions

| Decision | Outcome |
| --- | --- |
| Credentials | Main Sequence Secrets readable by the Job identity: `METATABLES_PYPI_TOKEN`, a project-scoped PyPI token, and `METATABLES_GITHUB_TOKEN`, with contents write access to this repository for stable releases. |
| Development serial | One past the highest `X.Y.Z.devN` on PyPI. The platform runs one plan per branch and file at a time and never retries a Job automatically, so each run selects its serial once. |
| Release evidence and replay | The Job log records the commit, version, file names and SHA-256 digests. A failed run is not retried; recovery follows [publishing](../../contributing/releasing.md). |
| Superseded release intents | Only admitted, non-superseded commits publish, following the platform's workflow semantics. |
| GitHub follow-up | The release is created at the released commit and triggers `docs.yml`. The next version reaches `development` only by fast-forward. |
| Migration coordination | Open. The previous API keeps serving during the upgrade, so each schema change must stay compatible with the previous release. |

## Adoption

The change ships as one cut-over: the workflow gains both Jobs, and the GitHub
publishers are removed in the same commit. `checks.yml` remains the required PR
check and `docs.yml` publishes documentation. The first `development` run verifies
the upgrade, deployment and development release; the stable path first runs on
the next merge into `main`.

## Acceptance and verification

- The migration Job reads the active Settings DataSource from its Environment's
  API as an organization admin. A non-admin identity or unreadable context fails
  before DDL; an Environment without an active runtime is skipped without DDL.
- Migration execution uses the candidate's system revisions, locking, progress,
  registration and permission setup. Failure prevents dependent rollout.
- API startup performs no migrations. Application-provider execution remains
  independent. Local Settings continues to use the shared bootstrap operation.
- Publication uses the admitted commit, correct channel/version and the exact
  validated package files. GitHub follow-up work refers to that same release.
- Repeated delivery, partial upload, failed tagging, concurrent version updates,
  revoked credentials and superseded work have explicit, verified outcomes.
- A documentation dispatch is correlated with the intended revision and its
  terminal outcome. There is no competing old publisher after cutover.
- Operator guides describe available behavior and recovery accurately before
  production enablement.

Use focused offline and local checks during implementation. Hosted Job credentials,
runtime persistence and deployment gates require actual environment verification;
source inspection or graph validation alone is insufficient. Container/database
matrix testing remains explicitly on demand. Backend/runtime tests do not become
CI or required merge checks; CI remains package, lint and documentation validation.

# Publishing MetaTables

The PyPI distribution is **`mainsequence-metatable`**. Python imports and the
command remain `metatables`. This repository uses the SDK's branch-based release
process: development pushes publish development builds; merges into `main`
publish stable builds. No manual upload or manually pushed release tag is needed.

## Branches and versions

| Branch | Purpose | Publication |
| --- | --- | --- |
| Feature branches | Reviewed implementation work | None |
| `development` | Integration and the next planned release | `X.Y.Z.devN` on each push |
| `main` | Stable releases, through pull requests | `X.Y.Z` on each merge |

`pyproject.toml` declares the next final version, initially `0.1.0`. The
development publisher appends `.devN`, using its GitHub workflow run number.
The edit is temporary and is never committed. PyPI is consulted to refuse used
versions, including yanked releases; it does not select the release number.
The first release works even when the project has no PyPI release history.

After publication, users install a stable release with:

```bash
python -m pip install mainsequence-metatable
```

Development releases are selected explicitly:

```bash
python -m pip install --pre mainsequence-metatable
```

## Access rule changes

A deployment does not apply a change to how MetaTables computes access; the daily
security check, or an administrator running it, does
([ADR 0023](../adr/api/0023-daily-security-check.md)). Access rules are `plan()`, the
table policy checks, the grant and revoke statements, routine securing and the owner
role in `src/metatables/api/backend/backends/`. Label a pull request that changes them
`access-rules`. `.github/release.yml` lists such pull requests under "Access rule
changes: run the security check after deploying" in the generated release notes.

## Upgrade Auto Ontology

The deployment image installs Auto Ontology at the commit in the `ontology` dependency group
of `pyproject.toml`; the published package does not depend on it. Its database migrations are
copied in `api/auto_ontology/migrations`, because its package leaves them out. Change both
together:

1. Set the new commit in `pyproject.toml`, run `uv lock`, and export `requirements.txt` as below.
2. Replace `alembic/versions/`, `alembic.ini` and `LICENSE` in `api/auto_ontology/migrations` with
   those of that commit. Keep `alembic/env.py`: it is ours, because Auto Ontology's would change a
   login that MetaTables shares. Check that no new migration names the schema `public` or
   `frontend`, or needs an extension.
3. Compare `frontend/prisma/schema.prisma` with the tables in `api/auto_ontology/database.py`, and
   run `tests/integrations/test_auto_ontology_service.py` with the `ontology` group installed: it
   checks that what `database.py` and `questions.py` replace in it still exists.
4. Run both Jobs and the API against a test database before releasing: with migrations of
   another commit, its API refuses to start.

## Release prerequisites

MetaTables and the Main Sequence SDK use the MIT License. Package metadata
declares `MIT`, and the license text is included in both the wheel and source
distribution.

CI installs dependencies from `uv.lock` and PyPI. An editable SDK checkout cannot
substitute for the published SDK in a release. The selected SDK artifact must
provide ordinary `Secret.get_by_uid`, independent Git source context,
`CallerAssertionVerifier.from_environment`, and the FastAPI request identity:
`mainsequence.server.fastapi.install_request_identity` and `User.get_logged_user`.

The next MetaTables stable release is `0.1.106`; its supported SDK range is
`mainsequence>=9.0.58,<10`. Development builds use `0.1.106.devN`.
SDK 9.0.58 adds streaming and endpoint pinning to `ResourceRelease.request()`.
The lockfile and deployment requirements both pin the stable SDK.

After an SDK release, verify the development dependency image before merging
MetaTables. If its build log reports no matching distribution, compare the
versions the builder lists with the stable pin. A successful local install can
precede availability on the builder's package index. Keep the stable pin and
confirm a fresh development build succeeds before promoting it.

SDK 9.0.54 was the first whose
`install_request_identity(app)` also answers the platform's deployment health path,
adds the CORS headers and writes the request log. Until now the platform's FastAPI
launcher added them around the app; the platform is removing that launcher, and a
hosted API revision deployed afterwards is not ready without them. For the same
reason the Analyst's Tau SDK is 3.0.11, the first that answers the health path itself.
0.1.21 is the first release whose hosted API installs the SDK request identity.
Since 2026-09-28 the platform's FastAPI launcher refuses an app without it, so a new
hosted API revision needs 0.1.21
([#34](https://github.com/MainSequenceCorp/MetaTables/issues/34),
[ADR 0017](../adr/api/0017-hosted-request-identity.md)).
SDK 9.0.14 is the first with the User `search` filter, `managed_by_caller`,
`workload_name`, Team members that may be workload Users, and caller reads, which
9.0.47 turned from `reads_as_caller()` into the per-read `as_caller=True`. The hosted API needs them to read the platform directory as its
caller and to name workloads
([ADR 0002](../adr/api/0002-application-administration-and-table-ownership.md)).
SDK 9.0.10 is the first whose `User` reads workload User rows.
SDK 9.0.49 is the first with `JobRun.abort_by_uid`, which a
cancelled orchestrator of Job mode uses to stop its node Job runs
([ADR 0032](../adr/client/0032-updater-nodes-run-as-job-runs.md)).
SDK 9.0.48 is the first that declares the platform's `own_workload`
access source. A Job's workload User holds it on its own Job, which is how a waiting run
reads the Job run of the run that holds its update
([ADR 0036](../adr/client/0036-a-waiting-run-ends-a-holder-whose-job-run-stopped.md)).
SDK 9.0.47 is the first whose directory reads take `as_caller=True`.
It removes `reads_as_caller()`, so a MetaTables API older than 0.1.88 refuses to start with it. SDK 9.0.44 is the first with `dependency_call`, which makes the
client's API calls spans of the caller's trace
([ADR 0033](../adr/client/0033-api-calls-join-the-callers-trace.md)). SDK 9.0.41 is the
first whose `Job.run_job` gives one run its own CPU, memory and GPUs, which a graph run in
Job runs needs ([ADR 0032](../adr/client/0032-updater-nodes-run-as-job-runs.md)). SDK 9.0.31 is the
first whose `Agent` parses platform Agent reads
without the retired `runtime_update`; with earlier SDKs the hosted API cannot name its
Analyst (ADR 0019). SDK 9.0.26 is the first whose request identity asks Team membership on
demand with `in_teams()` (SDK #225); caller assertions stop carrying Team UIDs.
SDK 9.0.9 is the first whose request identity exposes the caller's signed Team UIDs
and admin flag; hosted admission needs them to admit workload Users
([#37](https://github.com/MainSequenceCorp/MetaTables/issues/37)). SDK 9.0.4 is the first
whose caller-assertion verifier accepts the platform's EdDSA (Ed25519) caller
assertions; earlier SDKs verify only RS256, so a hosted API built with them cannot
authenticate platform callers. SDK 9.0.6 ships the verifier's dependencies in the
base package (there is no `server` extra) and bounds each call, retries included,
by its timeout without replaying a POST, which runtime-access discovery relies on.
Runtime compatibility is verified manually with the published artifact;
package/static CI does not establish runtime compatibility. When changing the SDK
minimum, update it in `pyproject.toml`, then run:

```bash
uv lock --upgrade-package mainsequence
uv export --locked --no-dev --no-hashes --extra agent --group ontology --format requirements-txt -o requirements.txt
uv sync --frozen --all-extras
uv run --frozen --all-extras python -m metatables.contracts.sdk
```

SDK 9.0.1 upgrade verification used a fresh Python 3.13 environment resolving
the built MetaTables 0.1.4 wheel and the published SDK together with their declared
dependencies. The SDK capability check and installed-wheel tests passed, including
approved application migrations over loopback HTTP, tutorial updaters and readers,
SQLite persistence across API restart, and copied client skills. These checks
exercise local SQLite; they do not establish hosted deployment or other database
engine compatibility. Each later release still requires its package checks.

The reusable `checks.yml` runs on pull requests and is called by both publishing
workflows. It checks the lockfile, Ruff, the documentation build, distribution
metadata, sources and resources. Feature pushes do not launch a duplicate run.

The full test suite, SDK compatibility, disposable PostgreSQL, all-engine
database contracts and installed-wheel runtime tests run manually and locally,
as described in [Testing](testing.md). GitHub Actions does not start backend
services or run these tests, including during publication.

## GitHub and PyPI setup

The repository is `MainSequenceCorp/MetaTables`. Configure these GitHub
environments and their allowed deployment branches:

| Environment | Allowed branch | Workflow |
| --- | --- | --- |
| `pypi` | `main` | `publish-to-pypi.yml` |
| `pypi-development` | `development` | `publish-dev-to-pypi.yml` |
| `github-pages` | `main` | `docs.yml` |

In the PyPI account's [Publishing settings](https://pypi.org/manage/account/publishing/),
both pending trusted publishers for `mainsequence-metatable` are registered
under `JoseMS`, with owner `MainSequenceCorp` and repository `MetaTables`:

| Workflow | Environment |
| --- | --- |
| `publish-dev-to-pypi.yml` | `pypi-development` |
| `publish-to-pypi.yml` | `pypi` |

The first publisher used creates the project and becomes an active publisher.
The other pending publisher does **not** become active automatically: after the
first development upload, add `publish-to-pypi.yml` with environment `pypi` in
the project's Publishing settings before the first stable release. Remove its
obsolete pending entry afterward. The workflow filename and environment must
match exactly. Pending publishers do not reserve the package name. This follows
[PyPI's publisher conversion logic](https://github.com/pypi/warehouse/blob/main/warehouse/oidc/views.py).

Trusted publishing uses GitHub OIDC and the PyPA publishing action. No long-lived
PyPI API token is required. See [PyPI's setup documentation](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).

Configure `main` to require pull requests and the `Package and static checks`
check. Backend tests are not required GitHub status checks.
Keep force pushes and deletion disabled. `development`
must share history with `main` and accept the release workflow's automatic push.
The `v*` tag rules restrict updates/deletion after creation. Enable GitHub Pages
with GitHub Actions as its deployment source.

GitHub Pages publishes the [public documentation](https://mainsequencecorp.github.io/MetaTables/).
Keep the Documentation URL in `pyproject.toml` and the links in the bundled
client skills in sync with this address.

## Publishing a stable release

1. Finish changes on `development` and confirm a development build passes CI
   and can be installed from PyPI in a fresh environment. Confirm that the
   project's Publishing settings contain the stable publisher described above.
2. Open a PR from `development` into `main` containing the intended final version
   and its matching lockfile.
3. Merge it with a **merge commit**. Squashing or rebasing breaks the shared
   branch history needed by the automatic merge back to `development`.

The stable workflow runs the shared checks, refuses duplicate versions or a tag
on another commit, builds/verifies the package, and uploads it. After the upload,
separate jobs create `vX.Y.Z` and the GitHub release, deploy the documentation,
and merge the released commit into `development`. If it still declares the
released version, the workflow bumps its patch number, updates `uv.lock` and names the
new version as the next release on this page and in
[Installation and connection](../client/installation-and-connection.md).
That automatic push uses the workflow token and does not trigger another
development publication.

For a minor or major release, declare that version deliberately on
`development`, regenerate its lockfile and name it on those two pages. The package
checks fail when they name another version than `pyproject.toml`
(`python scripts/dev_release_version.py --check-docs`). Every merge into `main` is a release;
even a documentation-only change there needs an unpublished version.

## Failure recovery

Before upload, failed checks publish nothing. Correct the problem on
`development` and push again. The development publisher can also be dispatched
manually, selecting `development`; each new run gets a new serial. Dispatching
it from another branch publishes nothing.

PyPI accepts each distribution filename once. Do not rerun a complete stable
publication after its upload succeeded. If tagging, documentation, or the next
version job failed afterward, rerun the failed jobs in the same release run.
If upload only partially succeeded, inspect PyPI's uploaded files before
retrying; do not replace existing files or assume a new build is identical.

Resolve a merge-back conflict on `development` while preserving both branch
histories and the intended next version. Then regenerate the lockfile and run
the shared checks. The documentation workflow can be dispatched from `main`
to recover its deployment independently.

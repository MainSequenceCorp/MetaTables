# Publishing MetaTables

The PyPI distribution is **`mainsequence-metatable`**. Python imports and the
command remain `metatables`. Releases run in the Main Sequence deployment workflow
`.mainsequence/workflows/metatables-api.yaml`
([ADR 0014](../adr/api/0014-main-sequence-release-jobs-and-production-migrations.md)):

```text
candidate image -> runtime upgrade Job -> API deployment -> release Job
```

A failed upgrade stops the rollout; a failed deployment stops publication. No
manual upload or manually pushed release tag is needed.

## Branches and versions

| Branch | Purpose | Publication |
| --- | --- | --- |
| Feature branches | Reviewed implementation work | None |
| `development` | Integration and the next planned release | `X.Y.Z.devN` on each synchronized commit |
| `main` | Stable releases, through pull requests | `X.Y.Z` on each merge |

`pyproject.toml` declares the next final version. A development release appends
`.devN`, one past the highest serial of that version already on PyPI. The edit is
temporary and is never committed. PyPI is consulted to refuse used versions,
including yanked releases; it does not select the release number. A newer commit
supersedes release work that has not started.

After publication, users install a stable release with:

```bash
python -m pip install mainsequence-metatable
```

Development releases are selected explicitly:

```bash
python -m pip install --pre mainsequence-metatable
```

## Release prerequisites

MetaTables and the Main Sequence SDK use the MIT License. Package metadata
declares `MIT`, and the license text is included in both the wheel and source
distribution.

The release Job installs dependencies from `uv.lock` and PyPI. An editable SDK
checkout cannot substitute for the published SDK in a release. The selected SDK
artifact must provide ordinary `Secret.get_by_uid`, independent Git source
context, and `CallerAssertionVerifier.from_environment` through its `server` extra.

The supported SDK range is `mainsequence[server]>=9.0.1,<10`; the minimum and
lockfile select published SDK `9.0.1`, which supplies those interfaces. Runtime
compatibility is verified manually with the published artifact; package/static
checks do not establish runtime compatibility. When changing the SDK minimum,
update it in `pyproject.toml`, then run:

```bash
uv lock --upgrade-package mainsequence
uv sync --frozen --all-extras
uv run --frozen --all-extras python -m metatables.sdk_compat
```

SDK 9.0.1 upgrade verification used a fresh Python 3.13 environment resolving
the built MetaTables 0.1.4 wheel and the published SDK together with their declared
dependencies. The SDK capability check and installed-wheel tests passed, including
approved application migrations over loopback HTTP, tutorial updaters and readers,
SQLite persistence across API restart, and copied client skills. These checks
exercise local SQLite; they do not establish hosted deployment or other database
engine compatibility. Each later release still requires its package checks.

GitHub's `checks.yml` runs on pull requests. Before publishing, the release Job
runs the same checks: the lockfile, Ruff, the documentation build, distribution
metadata, sources and resources.

The full test suite, SDK compatibility, disposable PostgreSQL, all-engine
database contracts and installed-wheel runtime tests run manually and locally,
as described in [Testing](testing.md). Neither GitHub nor the release Job starts
backend services or runs these tests.

## Main Sequence, PyPI and GitHub setup

The repository is `mainsequence-projects/MetaTables`. The Jobs run as an
organization-admin identity in each branch's Environment. Create these Main
Sequence Secrets, readable by that identity:

| Secret | Value | Used for |
| --- | --- | --- |
| `METATABLES_PYPI_TOKEN` | PyPI API token scoped to `mainsequence-metatable` | Every release |
| `METATABLES_GITHUB_TOKEN` | Fine-grained token with contents write access to this repository | Stable releases |

Rotate either Secret by replacing its value; the Job reads it at execution.

Configure `main` to require pull requests and the `Package and static checks`
check. Backend tests are not required GitHub status checks. Keep force pushes and
deletion disabled. `development` must share history with `main` and accept the
stable release's fast-forward update from `METATABLES_GITHUB_TOKEN`. The `v*` tag
rules restrict updates/deletion after creation. Enable GitHub Pages with GitHub
Actions as its deployment source, and allow `v*` tags to deploy to the
`github-pages` environment.

The configured Pages site is private and uses
`https://potential-doodle-wn39mnm.pages.github.io/`. Repository visibility and
documentation access follow the existing GitHub organization settings.

## Publishing a stable release

1. Finish changes on `development` and confirm its development release succeeded
   and installs from PyPI in a fresh environment.
2. Open a PR from `development` into `main` containing the intended final version
   and its matching lockfile.
3. Merge it with a **merge commit**. Squashing or rebasing breaks the shared
   branch history needed by the merge back to `development`.

On `main`, the release Job refuses a used version or a `vX.Y.Z` tag on another
commit, then builds, verifies and uploads the package. It then creates the GitHub
release at the released commit, which runs `docs.yml` for that tag, and merges
the released commit into `development`. If `development` still declares the
released version, the Job commits the next patch version and its lockfile entry.
That commit starts the next development release.

For a minor or major release, declare that version deliberately on
`development` and regenerate its lockfile. Every merge into `main` is a release;
even a documentation-only change there needs an unpublished version.

## Failure recovery

The Job log records the commit, version, distribution file names and their
SHA-256 digests. Failed Jobs are not retried automatically.

Before upload, failed checks publish nothing. Correct the problem on
`development` and push again; the next commit gets a new development serial.

PyPI accepts each distribution filename once. Do not rerun a stable release after
its upload succeeded. If the GitHub release or the next-version step failed
afterward, complete them with the same commands the Job runs, from a checkout of
the released commit with `GITHUB_TOKEN` set:

```bash
uv run --frozen --all-extras python -m scripts.github_release publish <VERSION> <COMMIT>
```

Each step skips work that is already done, and `development` only moves by
fast-forward. If upload only partially succeeded, inspect PyPI's uploaded files
before retrying; do not replace existing files or assume a new build is identical.

Resolve a merge-back conflict on `development` while preserving both branch
histories and the intended next version. Then regenerate the lockfile and run
the shared checks. The documentation workflow can be dispatched from `main` to
recover its deployment independently.

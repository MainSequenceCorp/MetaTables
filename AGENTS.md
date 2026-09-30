# Repository instructions

## Verification

- Container database tests are strictly on demand. Run `scripts.test_databases`,
  Docker builds, or Compose test services only when the user explicitly requests
  container/database-matrix testing for the current task.
- Requests to implement, fix, verify, commit, or merge do not authorize starting
  the container suite. An earlier container test request does not authorize runs
  for subsequent tasks.
- For routine changes, use the smallest relevant checks that do not require
  containers. Do not rerun the full regression suite by default.
- When container tests are explicitly requested, run the requested scope and
  clean up only the resources created by that run.
- Keep backend/runtime tests out of CI and required merge checks. CI is limited
  to package validation, lint and documentation checks.

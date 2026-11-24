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

## CodeRepository-Specific Instructions

This repository also deploys the MetaTables Analyst, a Harness Agent that finds, explains
and queries MetaTables read-only ([ADR 0019](docs/adr/agent/0019-metatables-analyst-agent.md)).
Its runtime instructions are `.tau/SYSTEM.md`. The deployed Agent reads only `.tau/`
(ms-tau-sdk ADR 0025); this file is for developers.

- Tools: `src/metatables/analyst/analysis.py` holds the seven read tools (`list_namespaces`, `list_tables`,
  `deep_search`, `describe_table`, `list_table_producers`, `run_sql`, `preview_rows`) over the API's REST contracts. The
  hosted API serves them over MCP at `/mcp` (`src/metatables/api/app/mcp.py`,
  [ADR 0021](docs/adr/agent/0021-api-serves-the-analyst-tools-over-mcp.md)), which the hosted agent
  declares as `mcp_applications`; `.tau/extensions/metatables_analyst/extension.py` registers them
  only in a local `ms-tau` session. Keep logic in `metatables.analyst.analysis` and the adapters thin.
- Skills: `discover-tables` and `analyze-with-sql` in `.tau/skills/`, declared in
  `.agents/agent_card.json`, beside the vendored pg-aiguide skills (see
  `PG_AIGUIDE_SOURCE`). The Agent does not read `.agents/skills/`: `ms_tau_sdk/` there is
  managed by `uv run ms-tau skills sync --path .`. The client skills that
  `metatables copy-metatables-skills` ships to other repositories are package data in
  `src/metatables/_client_skills/`.
- Deployment: the `metatables-analyst-agent` resource of `.mainsequence/workflows/metatables-api.yaml`,
  deployed after the API, with coding tools and Main Sequence MCP excluded. The agent reads only as the person each turn serves ([ADR 0020](docs/adr/agent/0020-analyst-reads-as-its-requester.md))
  and never writes.
- Validation: `python -m pytest -q tests/analyst`.

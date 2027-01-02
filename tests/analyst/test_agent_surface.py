"""The Analyst's card, workflow, Tau extension and skills agree (ADR 0019)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ms_tau_sdk", reason="install the agent extra")

from ms_tau_sdk.resources.loader import tau_resource_paths  # noqa: E402
from ms_tau_sdk.tools.skill_read import create_skill_read_tool  # noqa: E402
from tau_ai.fake import FakeProvider  # noqa: E402
from tau_coding import CodingSession, CodingSessionConfig  # noqa: E402
from tau_coding.skills import load_skills_with_diagnostics  # noqa: E402

from metatables.analyst import analysis, local  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TOOL_NAMES = ["list_namespaces", "list_tables", "deep_search", "describe_table", "list_table_producers",
              "run_sql", "preview_rows"]
# The deployed Analyst reads only `.tau` (ms-tau-sdk ADR 0025): its two skills and the ten
# vendored pg-aiguide skills. `.agents/skills` holds synced SDK skills; client skills are package data.
EXPECTED_SKILLS = {
    "discover-tables", "analyze-with-sql",
    "design-postgis-tables", "design-postgres-tables", "find-hypertable-candidates",
    "migrate-postgres-tables-to-hypertables", "pgvector-semantic-search", "postgres",
    "postgres-database-migration", "postgres-hybrid-text-search", "schema-exploration",
    "setup-timescaledb-hypertables",
}
DEVELOPMENT_FILES = ["src/metatables/_client_skills/metatables-table-discovery/SKILL.md",
                     ".agents/skills/ms_tau_sdk/tau_project_customization/SKILL.md", "AGENTS.md"]


def load_extension(**overrides):
    spec = importlib.util.spec_from_file_location(
        "metatables_analyst_extension", ROOT / ".tau/extensions/metatables_analyst/extension.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name, value in {"_local_mode": lambda: True, **overrides}.items():
        setattr(module, name, value)
    registered = []
    module.setup(type("Tau", (), {"register_tool": lambda self, tool: registered.append(tool)})())
    return {tool.name: tool for tool in registered}


def call(tool, **arguments):
    result = asyncio.run(tool.execute_fn("call-1", arguments, None, None))
    return json.loads(result.content[0].text), result.details


def test_card_workflow_and_entrypoint_describe_one_read_only_agent():
    card = json.loads((ROOT / ".agents/agent_card.json").read_text())
    assert card["name"] == "MetaTables Analyst" and card["description"]
    assert [s["id"] for s in card["skills"]] == ["discover-tables", "analyze-with-sql"]
    assert all(s["path"].startswith(".tau/skills/") and (ROOT / s["path"]).is_file() for s in card["skills"])
    assert card["capabilities"]["extensions"][0]["params"]["supportedResponseKinds"] == ["message"]

    # One workflow deploys the API and the agent; the agent follows the API (ADR 0019).
    workflow = yaml.safe_load((ROOT / ".mainsequence/workflows/metatables-api.yaml").read_text())
    assert sorted((ROOT / ".mainsequence/workflows").iterdir()) == [ROOT / ".mainsequence/workflows/metatables-api.yaml"]
    by_kind = {}
    for row in workflow["resources"]:
        by_kind.setdefault(row["kind"], []).append(row)
    [api, search], [resource] = by_kind["fastapi"], by_kind["harness_agent"]
    assert api["key"] == "metatables" and resource["key"] == "metatables-analyst"
    # The API finds the search service by its release name, the folder of its entry point (ADR 0038).
    assert search["key"] == "auto-ontology" and search["spec"]["source_path"] == "api/auto_ontology/main.py"
    assert api["spec"]["env_vars"] == [{"name": "METATABLES_ONTOLOGY_RELEASE", "value": "auto_ontology"}]
    # The API serves the read tools over MCP and the hosted agent uses them as the person
    # each turn serves (ADR 0020, ADR 0021).
    assert api["spec"]["mcp_enabled"] is True
    # The API sees its branch's Analyst, to name it in /runtime-context/ (ADR 0019), and
    # starts the daily security check from the Admin (ADR 0023).
    assert api["access"]["resources"] == [{"key": "metatables-analyst", "policy": "viewer"},
                                          {"key": "check-security", "policy": "editor"},
                                          {"key": "auto-ontology", "policy": "user"}]
    assert resource["spec"]["mcp_applications"] == [{"resource": "metatables"}]
    assert resource["acts_for_requester"] is True
    steps = workflow["execution"]["steps"]
    assert steps["agent_image"] == {"prepare_image": "metatables-analyst"}
    assert steps["deploy_agent"] == {"deploy": "metatables-analyst", "image_from": "agent_image",
                                     "needs": ["agent_image", "deploy_api"]}
    # The agent never reads Secrets.
    assert resource["access"] == {"branch": "reader"}
    spec = resource["spec"]
    assert spec["source_path"] == "api/metatables_analyst/main.py"
    assert (spec["llm_provider"], spec["llm_model"], spec["llm_thinking"]) == ("openai-codex", "gpt-5.6-luna", "medium")
    assert {e["name"]: e["value"] for e in spec["env_vars"]} == {
        "TAU_EXCLUDE_BASE_TOOLS": "true", "TAU_EXCLUDE_MAINSEQUENCE_MCP": "true"}
    assert "create_app()" in (ROOT / "api/metatables_analyst/main.py").read_text()
    assert (ROOT / ".tau/SYSTEM.md").read_text().count("deep_search") >= 3
    assert (ROOT / "AGENTS.md").read_text().count("## CodeRepository-Specific Instructions") == 1


def test_local_extension_registers_the_shared_tools_and_returns_json(monkeypatch):
    tools = load_extension()
    assert sorted(tools) == sorted(TOOL_NAMES)
    assert all(tool.parameters == spec.parameters for spec in analysis.TOOLS for tool in [tools[spec.name]])

    def local_api(method, path, *, params=None, json=None):
        if path.endswith("/schema-graph"):
            return {"nodes": [], "edges": []}
        return {"uid": "t-1", "identifier": "prices", "columns": []}

    monkeypatch.setattr(local, "local_api", local_api)
    body, details = call(tools["describe_table"], table_uid="t-1")
    assert (body["uid"], body["identifier"], details) == ("t-1", "prices", {"is_error": False})
    body, details = call(tools["deep_search"], phrases=[])
    assert details == {"is_error": True} and "phrase" in body["error"]


def test_hosted_extension_registers_nothing_because_tools_come_from_the_api_mcp():
    """Tau connects MCP applications only in hosted sessions (ADR 0021)."""
    assert load_extension(_local_mode=lambda: False) == {}


def test_vendored_skills_load_and_the_skill_scoped_read_follows_their_references(tmp_path):
    skills, diagnostics = load_skills_with_diagnostics(tau_resource_paths(ROOT, state_home=tmp_path))
    assert {skill.name for skill in skills} == EXPECTED_SKILLS
    assert all(skill.path.is_relative_to(ROOT / ".tau/skills") for skill in skills)
    assert not [d for d in diagnostics if d.severity != "info"]

    read = create_skill_read_tool(cwd=ROOT, skills=lambda: skills)
    guide = ROOT / ".tau/skills/postgres/references/schema-exploration/guide.md"
    result = asyncio.run(read.execute_fn("call-1", {"path": str(guide)}, None, None))
    assert "Explore a PostgreSQL database" in result.content[0].text
    for number, path in enumerate(DEVELOPMENT_FILES, 2):
        assert (ROOT / path).is_file()
        with pytest.raises(Exception, match="outside the available skills"):
            asyncio.run(read.execute_fn(f"call-{number}", {"path": str(ROOT / path)}, None, None))


class _MemoryStorage:
    def __init__(self):
        self.entries = []

    async def read_all(self):
        return list(self.entries)

    async def append(self, entry):
        self.entries.append(entry)


def test_the_deployed_analyst_reads_only_tau(tmp_path):
    """The session the SDK builds gets `.tau` alone: no `AGENTS.md`, no `.agents/skills`."""
    developer_text = "Container database tests are strictly on demand."
    assert developer_text in (ROOT / "AGENTS.md").read_text()

    async def run():
        session = await CodingSession.load(CodingSessionConfig(
            provider=FakeProvider([]), provider_name="fake", model="fake-model",
            storage=_MemoryStorage(), cwd=ROOT,
            tools=[create_skill_read_tool(cwd=ROOT, skills=lambda: session.skills)],
            resource_paths=tau_resource_paths(ROOT, state_home=tmp_path),
            project_extensions_enabled=False, trust_override="approve"))
        try:
            assert {skill.name for skill in session.skills} == EXPECTED_SKILLS
            assert not session.context_files
            assert [Path(path) for path in session.system_prompt_files] == [ROOT / ".tau/SYSTEM.md"]
            prompt = session.system_prompt
            assert prompt.startswith("# MetaTables Analyst")
            assert "## CodeRepository-Specific Instructions" not in prompt
            assert developer_text not in prompt
            excluded = {Path(d.path) for d in session.resource_diagnostics if d.kind == "context"}
            assert (ROOT / "AGENTS.md").resolve() in excluded
            read = next(tool for tool in session.tools if tool.name == "read")
            skill = await read.execute("call-1", {"path": ".tau/skills/discover-tables/SKILL.md"})
            assert "deep_search" in skill.content[0].text
            for number, path in enumerate(DEVELOPMENT_FILES, 2):
                with pytest.raises(Exception, match="outside the available skills"):
                    await read.execute(f"call-{number}", {"path": path})
        finally:
            await session.aclose()

    asyncio.run(run())

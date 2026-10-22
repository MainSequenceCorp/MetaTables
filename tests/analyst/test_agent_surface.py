"""The Analyst's card, workflow, Tau extension and skills agree (ADR 0019)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ms_tau_sdk", reason="install the agent extra")

from ms_tau_sdk.tools.skill_read import create_skill_read_tool  # noqa: E402
from tau_coding.resources import TauResourcePaths  # noqa: E402
from tau_coding.skills import load_skills_with_diagnostics  # noqa: E402

from metatables import analysis, analyst  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TOOL_NAMES = ["list_namespaces", "list_tables", "deep_search", "describe_table", "list_table_producers",
              "run_sql", "preview_rows"]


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
    assert all((ROOT / s["path"]).is_file() for s in card["skills"])
    assert card["capabilities"]["extensions"][0]["params"]["supportedResponseKinds"] == ["message"]

    # One workflow deploys the API and the agent; the agent follows the API (ADR 0019).
    workflow = yaml.safe_load((ROOT / ".mainsequence/workflows/metatables-api.yaml").read_text())
    assert sorted((ROOT / ".mainsequence/workflows").iterdir()) == [ROOT / ".mainsequence/workflows/metatables-api.yaml"]
    by_kind = {}
    for row in workflow["resources"]:
        by_kind.setdefault(row["kind"], []).append(row)
    [api], [resource] = by_kind["fastapi"], by_kind["harness_agent"]
    assert api["key"] == "metatables" and resource["key"] == "metatables-analyst-agent"
    # The API serves the read tools over MCP and the hosted agent uses them as the person
    # each turn serves (ADR 0020, ADR 0021).
    assert api["spec"]["mcp_enabled"] is True
    # The API sees its branch's Analyst, to name it in /runtime-context/ (ADR 0019), and
    # starts the daily security check from the Admin (ADR 0023).
    assert api["access"]["resources"] == [{"key": "metatables-analyst-agent", "policy": "viewer"},
                                          {"key": "check-security", "policy": "editor"}]
    assert resource["spec"]["mcp_applications"] == [{"resource": "metatables"}]
    assert resource["acts_for_requester"] is True
    steps = workflow["execution"]["steps"]
    assert steps["agent_image"] == {"prepare_image": "metatables-analyst-agent"}
    assert steps["deploy_agent"] == {"deploy": "metatables-analyst-agent", "image_from": "agent_image",
                                     "needs": ["agent_image", "deploy_api"]}
    # The agent never reads Secrets.
    assert resource["access"] == {"branch": "reader"}
    spec = resource["spec"]
    assert spec["source_path"] == "api/tau/main.py"
    assert (spec["llm_provider"], spec["llm_model"], spec["llm_thinking"]) == ("openai-codex", "gpt-5.6-luna", "medium")
    assert {e["name"]: e["value"] for e in spec["env_vars"]} == {
        "TAU_EXCLUDE_BASE_TOOLS": "true", "TAU_EXCLUDE_MAINSEQUENCE_MCP": "true"}
    assert "create_app()" in (ROOT / "api/tau/main.py").read_text()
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

    monkeypatch.setattr(analyst, "local_api", local_api)
    body, details = call(tools["describe_table"], table_uid="t-1")
    assert (body["uid"], body["identifier"], details) == ("t-1", "prices", {"is_error": False})
    body, details = call(tools["deep_search"], phrases=[])
    assert details == {"is_error": True} and "phrase" in body["error"]


def test_hosted_extension_registers_nothing_because_tools_come_from_the_api_mcp():
    """Tau connects MCP applications only in hosted sessions (ADR 0021)."""
    assert load_extension(_local_mode=lambda: False) == {}


def test_vendored_skills_load_and_the_skill_scoped_read_follows_their_references(tmp_path):
    paths = TauResourcePaths(root=tmp_path / "home", cwd=ROOT, agents_root=tmp_path / "agents")
    skills, diagnostics = load_skills_with_diagnostics(paths)
    names = {skill.name for skill in skills}
    assert {"postgres", "schema-exploration", "discover-tables", "analyze-with-sql"} <= names
    assert not [d for d in diagnostics if d.severity != "info"]

    read = create_skill_read_tool(cwd=ROOT, skills=lambda: skills)
    guide = ROOT / ".tau/skills/postgres/references/schema-exploration/guide.md"
    result = asyncio.run(read.execute_fn("call-1", {"path": str(guide)}, None, None))
    assert "Explore a PostgreSQL database" in result.content[0].text
    with pytest.raises(Exception, match="outside the available skills"):
        asyncio.run(read.execute_fn("call-2", {"path": str(ROOT / "AGENTS.md")}, None, None))

"""The hosted API serves the Analyst's read tools over MCP at /mcp (ADR 0021)."""

from __future__ import annotations

import json
from uuid import uuid4

from metatables.analyst import analysis
from metatables.api.backend.persistence.updates import UpdateRepository
from tests.e2e.test_ontology_api import ontology_api  # noqa: F401  (fixture)

ACCEPT = {"accept": "application/json, text/event-stream"}


def rpc(http, headers, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params else {})}
    response = http.post("/mcp", headers={**headers, **ACCEPT}, json=body)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def call(http, headers, name, arguments):
    result = rpc(http, headers, "tools/call", {"name": name, "arguments": arguments})
    return json.loads(result["content"][0]["text"]), result["isError"]


def test_mcp_serves_the_read_tools_through_the_rest_routes(platform_caller_assertions, ontology_api):  # noqa: F811
    headers = platform_caller_assertions.headers(ontology_api.user_uid)

    listed = rpc(ontology_api.http, headers, "tools/list")["tools"]
    assert [tool["name"] for tool in listed] == [tool.name for tool in analysis.TOOLS]
    assert [tool["inputSchema"] for tool in listed] == [tool.parameters for tool in analysis.TOOLS]

    found, failed = call(ontology_api.http, headers, "deep_search", {"phrases": ["price"], "describe": 1})
    identifiers = [candidate["identifier"] for candidate in found["candidates"]]
    assert not failed and identifiers[0] == "valmer_mx_sovereign_eod"
    assert "secret_bond_prices" not in identifiers
    assert found["described"][0]["time_index"]["name"] == "valuation_date"
    namespaces, _ = call(ontology_api.http, headers, "list_namespaces", {})
    assert {namespace["name"] for namespace in namespaces["namespaces"]} == {"valmer", "markets", "ledger"}

    hidden, failed = call(ontology_api.http, headers, "describe_table",
                          {"table_uid": str(ontology_api.uids["secret_bond_prices"])})
    assert failed and hidden["error"].startswith("HTTP 404")
    invalid, failed = call(ontology_api.http, headers, "deep_search", {"phrases": [" "]})
    assert failed and "phrase" in invalid["error"]


def test_mcp_lists_producers_with_declared_branches_of_visible_time_index_tables(
        platform_caller_assertions, ontology_api):  # noqa: F811
    branch = uuid4()
    config = {"configuration_schema_version": 2,
              "table_updater_class_import_path": {"module": "example", "qualname": "Producer"}}
    with ontology_api.factory() as session:
        for name, update_hash, declared in (("valmer_mx_sovereign_eod", "declared", branch),
                                            ("valmer_mx_sovereign_eod", "undeclared", None),
                                            ("secret_bond_prices", "hidden", branch)):
            UpdateRepository(session).register_update(
                output_table_uid=ontology_api.uids[name], update_hash=update_hash,
                build_configuration=config, code_repository_branch_uid=declared)
        session.commit()
    headers = platform_caller_assertions.headers(ontology_api.user_uid)

    def producers(name):
        return call(ontology_api.http, headers, "list_table_producers", {"table_uid": str(ontology_api.uids[name])})

    listed, failed = producers("valmer_mx_sovereign_eod")
    assert not failed and listed["supported"] and (listed["count"], listed["truncated"]) == (2, False)
    assert {p["update_hash"]: p["code_repository_branch_uid"] for p in listed["producers"]} == {
        "declared": str(branch), "undeclared": None}
    assert all("build_configuration" not in p and "update_details" not in p for p in listed["producers"])
    empty, failed = producers("fx_spot")
    assert not failed and empty["supported"] and (empty["count"], empty["producers"]) == (0, [])
    relational, failed = producers("ledger_accounts")
    assert not failed and relational["supported"] is False and relational["producers"] == []
    hidden, failed = producers("secret_bond_prices")
    assert failed and hidden["error"].startswith("HTTP 404")


def test_mcp_requires_a_verified_caller(platform_caller_assertions, ontology_api):  # noqa: F811
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert ontology_api.http.post("/mcp", headers=ACCEPT, json=body).status_code == 401
    assert ontology_api.http.get("/mcp", headers=platform_caller_assertions.headers(ontology_api.user_uid)).status_code == 405


def test_each_tool_declares_how_long_an_agent_should_wait(platform_caller_assertions, ontology_api):  # noqa: F811
    # ms-tau-sdk reads a tool's limit from its `_meta`; an undeclared tool would get 60 s.
    from mcp import types
    from ms_tau_sdk.tools.mcp_connection import declared_timeout

    headers = platform_caller_assertions.headers(ontology_api.user_uid)
    listed = rpc(ontology_api.http, headers, "tools/list")["tools"]
    declared = {tool["name"]: declared_timeout(types.Tool.model_validate(tool), invalid_event="invalid")
                for tool in listed}
    assert declared == {tool.name: float(tool.timeout_seconds) for tool in analysis.TOOLS}
    assert declared["deep_search"] == 300 and declared["run_sql"] == 120

"""deep_search runs through the client against the real search API (ADR 0018, ADR 0019)."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from mainsequence.client import base

from metatables import MetaTable, analyst, endpoint, models, transport
from metatables.analyst import delegation
from tests.e2e.test_table_search_api import search_api  # noqa: F401  (fixture)


def route_client(monkeypatch, http):
    def request(*, r_type, url, payload=None, **_kwargs):
        payload = payload or {}
        return http.request(r_type, urlsplit(url).path, params=payload.get("params"), json=payload.get("json"))

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(MetaTable, "_sdk_owned_query_context", classmethod(lambda cls, operation: {}))
    monkeypatch.setattr(models, "make_request", request)
    monkeypatch.setattr(base, "make_request", request)


def test_deep_search_finds_only_visible_tables_and_describes_them(search_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, search_api.http)

    result = analyst.deep_search(["bond prices", "government debt valuations"], describe=2)

    found = [c["identifier"] for c in result["candidates"]]
    assert found[0] == "valmer_mx_sovereign_eod"
    assert "secret_bond_prices" not in found
    assert result["keyword_only_phrases"] == ["bond prices", "government debt valuations"]
    best = result["candidates"][0]
    assert best["matched_columns"][:2] == ["clean_price", "dirty_price"]
    described = result["described"][0]
    assert described["uid"] == str(search_api.uids["valmer_mx_sovereign_eod"])
    assert described["time_index"]["name"] == "valuation_date"
    assert described["time_index"]["cadence"] == "1d"
    assert {c["name"] for c in described["columns"]} >= {"isin", "clean_price"}
    assert analyst.describe_table(search_api.uids["secret_bond_prices"]).get("error")


def test_list_namespaces_counts_only_readable_tables(search_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, search_api.http)

    result = analyst.list_namespaces()

    by_name = {n["name"]: n for n in result["namespaces"]}
    assert set(by_name) == {"valmer", "markets", "ledger"}
    assert (by_name["markets"]["relational_tables"], by_name["markets"]["time_index_tables"]) == (1, 1)
    assert (by_name["valmer"]["relational_tables"], by_name["valmer"]["time_index_tables"]) == (0, 1)
    assert result["count"] == 3 and result["truncated"] is False
    assert [n["name"] for n in analyst.list_namespaces(search="VAL")["namespaces"]] == ["valmer"]


class DelegatedClient:
    """Stands in for the Agent's platform_client(delegation="required")."""

    def __init__(self, http):
        self.http, self.calls = http, []

    async def call_release(self, release_uid, method, path, *, params=None, json=None, content=None):
        self.calls.append((release_uid, method, path))
        return await asyncio.to_thread(self.http.request, method, path, params=params, json=json, content=content)


def test_hosted_tools_reach_the_api_only_through_the_delegation(search_api, monkeypatch):  # noqa: F811
    """ADR 0020: every call goes to the API release through the delegated client, never as the Agent."""
    release = str(uuid4())
    monkeypatch.setattr(delegation, "_release_uid", [])
    monkeypatch.setattr(delegation, "api_release_uid", lambda: release)
    monkeypatch.setattr(MetaTable, "_sdk_owned_query_context", classmethod(lambda cls, operation: {}))
    monkeypatch.setattr(transport, "_release_access", lambda *args: pytest.fail("Requested the Agent's release access"))
    monkeypatch.setattr(endpoint, "_discover", lambda *args: pytest.fail("Ran the Agent's API discovery"))
    client = DelegatedClient(search_api.http)

    found = asyncio.run(analyst.call_for_requester(
        client, analyst.deep_search, {"phrases": ["bond prices"], "describe": 1}))
    namespaces = asyncio.run(analyst.call_for_requester(client, analyst.list_namespaces, {}))
    tables = asyncio.run(analyst.call_for_requester(client, analyst.list_tables, {}))

    identifiers = [candidate["identifier"] for candidate in found["candidates"]]
    assert identifiers[0] == "valmer_mx_sovereign_eod" and "secret_bond_prices" not in identifiers
    assert found["described"][0]["time_index"]["name"] == "valuation_date"
    assert {namespace["name"] for namespace in namespaces["namespaces"]} == {"valmer", "markets", "ledger"}
    assert "error" not in tables and tables["count"] >= 1
    assert {uid for uid, _, _ in client.calls} == {release}
    assert all(path.startswith("/") for _, _, path in client.calls)

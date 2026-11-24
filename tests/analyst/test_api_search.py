"""The local Analyst's tools run through the client against the real API (ADR 0018, ADR 0021)."""

from __future__ import annotations

from urllib.parse import urlsplit

from mainsequence.client import base as sdk_base

from metatables import MetaTable
from metatables.analyst import analysis
from metatables.analyst.local import local_api
from metatables.models import base
from tests.e2e.test_table_search_api import search_api  # noqa: F401  (fixture)


def route_client(monkeypatch, http):
    def request(*, r_type, url, payload=None, **_kwargs):
        payload = payload or {}
        return http.request(r_type, urlsplit(url).path, params=payload.get("params"), json=payload.get("json"))

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(MetaTable, "_sdk_owned_query_context", classmethod(lambda cls, operation: {}))
    monkeypatch.setattr(base, "make_request", request)
    monkeypatch.setattr(sdk_base, "make_request", request)


def test_deep_search_finds_only_visible_tables_and_describes_them(search_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, search_api.http)

    result = analysis.deep_search(local_api, ["bond prices", "government debt valuations"], describe=2)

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
    assert analysis.describe_table(local_api, search_api.uids["secret_bond_prices"]).get("error")


def test_list_namespaces_counts_only_readable_tables(search_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, search_api.http)

    result = analysis.list_namespaces(local_api)

    by_name = {n["name"]: n for n in result["namespaces"]}
    assert set(by_name) == {"valmer", "markets", "ledger"}
    assert (by_name["markets"]["relational_tables"], by_name["markets"]["time_index_tables"]) == (1, 1)
    assert (by_name["valmer"]["relational_tables"], by_name["valmer"]["time_index_tables"]) == (0, 1)
    assert result["count"] == 3 and result["truncated"] is False
    assert [n["name"] for n in analysis.list_namespaces(local_api, search="VAL")["namespaces"]] == ["valmer"]


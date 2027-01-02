"""The local Analyst's tools run through the client against the real API (ADR 0021, ADR 0038)."""

from __future__ import annotations

from urllib.parse import urlsplit

from mainsequence.client import base as sdk_base

from metatables import MetaTable
from metatables.analyst import analysis
from metatables.analyst.local import local_api
from metatables.api.backend.persistence.models import MetaTable as CatalogTable
from metatables.models import base
from tests.e2e.test_ontology_api import ontology_api  # noqa: F401  (fixture)


def route_client(monkeypatch, http):
    def request(*, r_type, url, payload=None, **_kwargs):
        payload = payload or {}
        return http.request(r_type, urlsplit(url).path, params=payload.get("params"), json=payload.get("json"))

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(MetaTable, "_sdk_owned_query_context", classmethod(lambda cls, operation: {}))
    monkeypatch.setattr(base, "make_request", request)
    monkeypatch.setattr(sdk_base, "make_request", request)


def test_deep_search_finds_only_visible_tables_and_describes_them(ontology_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, ontology_api.http)

    result = analysis.deep_search(local_api, ["price", "govvies"], question="latest clean prices", describe=2)

    found = [c["identifier"] for c in result["candidates"]]
    assert found[0] == "valmer_mx_sovereign_eod"
    assert "secret_bond_prices" not in found
    best = result["candidates"][0]
    assert best["matched_columns"] == ["clean_price", "dirty_price"]
    assert best["terms"] == ["Sovereign Valuation"] and best["from_question"] is True
    assert result["sql"] == "SELECT isin, clean_price FROM valmer_mx_sovereign_eod"
    described = result["described"][0]
    assert described["uid"] == str(ontology_api.uids["valmer_mx_sovereign_eod"])
    assert described["time_index"]["name"] == "valuation_date"
    assert described["time_index"]["cadence"] == "1d"
    assert {c["name"] for c in described["columns"]} >= {"isin", "clean_price"}
    assert analysis.describe_table(local_api, ontology_api.uids["secret_bond_prices"]).get("error")


def test_the_analyst_returns_the_concept_name_a_project_declared(ontology_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, ontology_api.http)
    uid = ontology_api.uids["valmer_mx_sovereign_eod"]

    def returned():
        """The name in each output, for a phrase that matches a term and for a question."""
        phrase = analysis.deep_search(local_api, ["govvies"])
        question = analysis.deep_search(local_api, question="latest clean prices")
        for result in (phrase, question):
            assert [c["uid"] for c in result["candidates"]] == [str(uid)]
        assert phrase["candidates"][0]["terms"] == ["Sovereign Valuation"]
        return [phrase["candidates"][0]["concept_name"], phrase["described"][0]["concept_name"],
                question["candidates"][0]["concept_name"], question["described"][0]["concept_name"],
                analysis.describe_table(local_api, uid)["concept_name"]]

    # The identifier and the matched term never stand in for a name nobody declared.
    assert returned() == [None] * 5

    with ontology_api.factory() as session:
        session.get(CatalogTable, uid).concept_name = "Sovereign Bond Price"
        session.get(CatalogTable, ontology_api.uids["secret_bond_prices"]).concept_name = "Restricted Price"
        session.commit()
    # returned() also checks that the table the caller cannot see stays out.
    assert returned() == ["Sovereign Bond Price"] * 5


def test_deep_search_says_when_auto_ontology_is_not_deployed(ontology_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, ontology_api.http)
    ontology_api.app.state.ontology_client = None

    result = analysis.deep_search(local_api, ["price"])

    assert "ontology_not_deployed" in result["error"] and "Auto Ontology" in result["error"]


def test_list_namespaces_counts_only_readable_tables(ontology_api, monkeypatch):  # noqa: F811
    route_client(monkeypatch, ontology_api.http)

    result = analysis.list_namespaces(local_api)

    by_name = {n["name"]: n for n in result["namespaces"]}
    assert set(by_name) == {"valmer", "markets", "ledger"}
    assert (by_name["markets"]["relational_tables"], by_name["markets"]["time_index_tables"]) == (1, 1)
    assert (by_name["valmer"]["relational_tables"], by_name["valmer"]["time_index_tables"]) == (0, 1)
    assert result["count"] == 3 and result["truncated"] is False
    assert [n["name"] for n in analysis.list_namespaces(local_api, search="VAL")["namespaces"]] == ["valmer"]


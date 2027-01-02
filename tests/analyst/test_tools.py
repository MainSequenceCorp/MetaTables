"""The Analyst tools compose API reads into what the agent needs (ADR 0019, ADR 0021)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from metatables.analyst import analysis


def table(uid, identifier, *, namespace="markets", time_indexed=False, schema="public", **declared):
    return {
        **declared,
        "uid": uid, "identifier": identifier, "namespace": namespace, "description": f"{identifier} rows",
        "physical_schema": schema, "physical_table_name": identifier, "time_indexed": time_indexed,
        "labels": ["fixed-income"], "data_source_uid": "source-1",
        "data_source": {"uid": "source-1", "class_type": "timescale"},
        "columns": [{"name": "price", "data_type": "float64", "ordinal_position": 2},
                    {"name": "time_index", "data_type": "datetime", "ordinal_position": 1,
                     "description": "UTC close"},
                    *([{"name": "api_key", "data_type": "string", "ordinal_position": 3,
                        "encryption": {"secret": "BONDS_KEY"}}] if identifier == "bonds" else [])],
        "time_indexed_profile": {
            "time_index_name": "time_index", "index_names": ["time_index", "isin"], "cadence": "1d",
            "earliest_index_value": "2024-01-02T00:00:00", "last_time_index_value": "2026-10-03T00:00:00",
        } if time_indexed else None,
    }


TABLES = {
    "t-prices": table("t-prices", "bond_prices", time_indexed=True),
    "t-bonds": table("t-bonds", "bonds", concept_name="Government Bond"),
    "t-quotes": table("t-quotes", "bond_quotes", concept_name="Bond Quote"),
    "t-issuers": table("t-issuers", "issuers", concept_name=None),
}
GRAPHS = {
    "t-prices": {
        "nodes": [{"uid": "t-prices", "physical_schema": "public", "physical_table_name": "bond_prices"},
                  {"uid": "t-issuers", "physical_schema": "public", "physical_table_name": "issuers"},
                  {"uid": "t-trades", "physical_schema": "public", "physical_table_name": "trades"}],
        "edges": [{"source_uid": "t-prices", "target_uid": "t-issuers",
                   "source_columns": ["issuer_uid"], "target_columns": ["uid"]},
                  {"source_uid": "t-trades", "target_uid": "t-prices",
                   "source_columns": ["isin", "time_index"], "target_columns": ["isin", "time_index"]}],
    },
}
PRODUCERS = {
    "t-prices": [
        {"uid": f"u-{n}", "update_hash": f"prices_{n}", "code_repository_branch_uid": branch,
         "table_updater_source_code": "https://git.example.test/prices.py",
         "table_updater_source_code_git_hash": "a" * 40, "labels": ["daily"],
         "build_configuration": {"configuration_schema_version": 2},
         "update_details": {"last_update": "2026-10-03T00:00:00"}, "output_table": TABLES["t-prices"]}
        for n, branch in enumerate(["b-1", None, "b-1"])
    ],
}
HITS = {
    "bond prices": [("t-prices", ["price"]), ("t-quotes", [])],
    "sovereign debt": [("t-bonds", []), ("t-prices", ["price"])],
}


@pytest.fixture
def catalog():
    """A stand-in for the API's REST contracts, recording every call."""
    calls = []

    def api(method, path, *, params=None, json=None):
        calls.append((method, path, params, json))
        parts = path.strip("/").split("/")
        if path == "/ontology/search/":
            if params["q"] == "not deployed":
                raise RuntimeError("501 ontology_not_deployed")
            return {"q": params["q"], "results": [
                {"table": TABLES[uid], "matched_columns": columns,
                 "terms": [{"name": "Sovereign Valuation", "synonyms": []}] if uid == "t-bonds" else []}
                for uid, columns in HITS.get(params["q"], [])]}
        if path == "/ontology/deep-search/":
            return {"question": params["question"], "answered": True,
                    "sql": "SELECT price FROM bond_prices", "tables": [TABLES["t-quotes"]]}
        if path.startswith("/meta-tables/?") or path == "/meta-tables/":
            offset = int(parse_qs(urlsplit(path).query).get("offset", ["0"])[0])
            rows = list(TABLES.values())[offset:offset + 2]
            following = f"https://api.example.test/meta-tables/?offset={offset + 2}&limit=2"
            return {"count": len(TABLES), "results": rows,
                    "next": following if offset + 2 < len(TABLES) else None}
        if path == "/meta-tables/run-query/":
            if "other_source" in json["sql"]:
                raise RuntimeError("409 data_source_not_selected_runtime")
            return {"ok": True, "results": [{"n": 3}], "truncated": False, "row_count": 1}
        if parts[-1] == "read":
            return {"rows": []}
        if parts[-1] == "schema-graph":
            return GRAPHS.get(parts[1], {"nodes": [], "edges": []})
        if parts[-1] == "updates":
            rows = PRODUCERS.get(parts[1], [])
            return {"count": len(rows), "results": rows[:params["limit"]], "next": None, "previous": None}
        if parts[1] not in TABLES:
            raise RuntimeError("MetaTable not found.")
        return TABLES[parts[1]]

    return SimpleNamespace(api=api, calls=calls)


def test_deep_search_merges_phrases_and_describes_the_best_candidates(catalog):
    result = analysis.deep_search(catalog.api, ["bond prices", " sovereign  debt ", "Bond Prices", "SOVEREIGN DEBT"],
                                  describe=2)

    assert result["phrases"] == ["bond prices", "sovereign debt"]
    searches = [params for _, path, params, _ in catalog.calls if path == "/ontology/search/"]
    assert searches == [{"q": phrase, "limit": 10} for phrase in result["phrases"]]
    assert result["sql"] is None and result["question"] is None
    candidates = {c["uid"]: c for c in result["candidates"]}
    assert [c["uid"] for c in result["candidates"]][:2] == ["t-prices", "t-bonds"]
    assert candidates["t-prices"]["phrases"] == ["bond prices", "sovereign debt"]
    assert candidates["t-prices"]["matched_columns"] == ["price"]
    assert [d["uid"] for d in result["described"]] == ["t-prices", "t-bonds"]
    assert result["related"] == [
        {"table_uid": "t-issuers", "table": "public.issuers", "via": "t-prices"},
        {"table_uid": "t-trades", "table": "public.trades", "via": "t-prices"},
    ]


def test_deep_search_asks_a_question_and_returns_the_sql_to_run(catalog):
    result = analysis.deep_search(catalog.api, ["bond prices"], question="What is the latest bond price?")

    assert result["sql"] == "SELECT price FROM bond_prices"
    by_uid = {c["uid"]: c for c in result["candidates"]}
    assert by_uid["t-quotes"]["from_question"] is True
    assert ("GET", "/ontology/deep-search/", {"question": "What is the latest bond price?"}, None) in catalog.calls


def test_the_declared_concept_name_is_returned_apart_from_the_matched_terms(catalog):
    result = analysis.deep_search(catalog.api, ["sovereign debt"], question="What is the latest bond price?")

    candidates = {c["uid"]: c for c in result["candidates"]}
    assert candidates["t-bonds"]["concept_name"] == "Government Bond"
    assert candidates["t-bonds"]["terms"] == ["Sovereign Valuation"]
    assert candidates["t-quotes"]["concept_name"] == "Bond Quote" and candidates["t-quotes"]["from_question"] is True
    assert {d["uid"]: d["concept_name"] for d in result["described"]} == {
        "t-bonds": "Government Bond", "t-prices": None, "t-quotes": "Bond Quote"}
    assert analysis.describe_table(catalog.api, "t-bonds")["concept_name"] == "Government Bond"


def test_a_table_without_a_declared_concept_name_returns_null(catalog):
    # An API that does not return the name yet, and a table whose project declared none.
    assert "concept_name" not in TABLES["t-prices"] and TABLES["t-issuers"]["concept_name"] is None

    for uid in ("t-prices", "t-issuers"):
        detail = analysis.describe_table(catalog.api, uid)
        assert detail["identifier"] and detail["concept_name"] is None
    found = analysis.deep_search(catalog.api, ["bond prices"])["candidates"]
    assert {c["uid"]: c["concept_name"] for c in found} == {"t-prices": None, "t-quotes": "Bond Quote"}


def test_deep_search_reports_a_deployment_without_auto_ontology(catalog):
    result = analysis.deep_search(catalog.api, ["not deployed"])

    assert result == {"error": "501 ontology_not_deployed", "phrase": "not deployed"}


def test_deep_search_requires_one_to_six_phrases(catalog):
    with pytest.raises(ValueError):
        analysis.deep_search(catalog.api, [" ", ""])
    with pytest.raises(ValueError):
        analysis.deep_search(catalog.api, [f"phrase {n}" for n in range(7)])


def test_describe_table_reports_engine_time_coverage_and_keys_both_ways(catalog):
    detail = analysis.describe_table(catalog.api, "t-prices")

    assert detail["physical_name"] == "public.bond_prices" and detail["engine"] == "timescale"
    assert detail["labels"] == ["fixed-income"]
    assert [c["name"] for c in detail["columns"]] == ["time_index", "price"]
    assert detail["time_index"] == {"name": "time_index", "index_names": ["time_index", "isin"],
                                    "cadence": "1d", "earliest": "2024-01-02T00:00:00",
                                    "latest": "2026-10-03T00:00:00"}
    assert detail["foreign_keys"] == [{"columns": ["issuer_uid"], "table": "public.issuers",
                                       "table_uid": "t-issuers", "table_columns": ["uid"]}]
    assert detail["referenced_by"] == [{"columns": ["isin", "time_index"], "table": "public.trades",
                                        "table_uid": "t-trades", "table_columns": ["isin", "time_index"]}]
    assert ("GET", "/meta-tables/t-prices/schema-graph", {"depth": 1, "include_incoming": "true"}, None) in catalog.calls
    assert analysis.describe_table(catalog.api, "missing") == {"error": "MetaTable not found.", "table_uid": "missing"}


def test_describe_table_marks_columns_encrypted_in_the_application(catalog):
    columns = {c["name"]: c for c in analysis.describe_table(catalog.api, "t-bonds")["columns"]}
    assert columns["api_key"]["encrypted"] is True
    assert columns["api_key"]["encryption_secret"] == "BONDS_KEY"
    assert "cannot read, filter or compare" in columns["api_key"]["note"]
    assert "encrypted" not in columns["price"]


def test_list_table_producers_returns_declared_branches_without_configuration(catalog):
    result = analysis.list_table_producers(catalog.api, "t-prices", limit=2)

    assert (result["table_uid"], result["identifier"], result["supported"]) == ("t-prices", "bond_prices", True)
    assert result["count"] == 3 and result["truncated"] is True
    assert [p["code_repository_branch_uid"] for p in result["producers"]] == ["b-1", None]
    assert result["producers"][0] == {"uid": "u-0", "update_hash": "prices_0", "code_repository_branch_uid": "b-1",
                                      "source_code": "https://git.example.test/prices.py",
                                      "source_code_git_hash": "a" * 40, "labels": ["daily"]}
    assert ("GET", "/meta-tables/t-prices/updates", {"limit": 2}, None) in catalog.calls

    # Only time-index tables have producers; the tool says so instead of reading the route.
    catalog.calls.clear()
    assert analysis.list_table_producers(catalog.api, "t-bonds") == {
        "table_uid": "t-bonds", "identifier": "bonds", "supported": False, "producers": [],
        "reason": "Only time-index tables have registered producers."}
    assert [path for _, path, _, _ in catalog.calls] == ["/meta-tables/t-bonds/"]
    assert analysis.list_table_producers(catalog.api, "missing") == {"error": "MetaTable not found.",
                                                                     "table_uid": "missing"}
    with pytest.raises(ValueError):
        analysis.list_table_producers(catalog.api, "t-prices", limit=101)


def test_run_sql_passes_limits_and_points_other_sources_to_preview_rows(catalog):
    result = analysis.run_sql(catalog.api, "t-prices", "select count(*) as n from public.bond_prices", max_rows=10)

    assert result == {"data_source_uid": "source-1", "rows": [{"n": 3}], "row_count": 1,
                      "truncated": False, "max_rows": 10}
    assert catalog.calls[-1][3] == {"sql": "select count(*) as n from public.bond_prices",
                                    "data_source_uid": "source-1",
                                    "limits": {"max_rows": 10, "statement_timeout_ms": 15000}}
    failed = analysis.run_sql(catalog.api, "t-prices", "select * from other_source")
    assert "data_source_not_selected_runtime" in failed["error"] and "preview_rows" in failed["hint"]
    for bad in ({"max_rows": 0}, {"max_rows": 1001}, {"statement_timeout_ms": 60001}):
        with pytest.raises(ValueError):
            analysis.run_sql(catalog.api, "t-prices", "select 1", **bad)
    with pytest.raises(ValueError):
        analysis.run_sql(catalog.api, "t-prices", "  ")


def test_list_tables_follows_pages_groups_by_namespace_and_reports_truncation(catalog):
    result = analysis.list_tables(catalog.api, limit=3)

    assert result["count"] == 3 and result["truncated"] is True
    assert [t["identifier"] for t in result["namespaces"]["markets"]] == ["bond_prices", "bonds", "bond_quotes"]
    # Pagination links name the API's host; only their path and query are followed.
    assert [path for _, path, _, _ in catalog.calls] == ["/meta-tables/", "/meta-tables/?offset=2&limit=2"]


def test_preview_rows_bounds_the_read(catalog):
    assert analysis.preview_rows(catalog.api, "t-bonds", filters=[{"column": "isin", "value": "X"}], limit=5) == {"rows": []}
    assert catalog.calls == [("POST", "/meta-tables/t-bonds/read/", None, {
        "columns": None, "filters": [{"column": "isin", "value": "X"}], "order_by": [],
        "limit": 5, "offset": 0, "statement_timeout_ms": 15000})]
    with pytest.raises(ValueError):
        analysis.preview_rows(catalog.api, "t-bonds", limit=201)

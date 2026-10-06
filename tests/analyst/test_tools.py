"""The Analyst tools compose client reads into what the agent needs (ADR 0019)."""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from metatables import MetaTable, TableSearchResult, TimeIndexMetaTable, analyst
from metatables.models import MetaTableColumnPayload, TableSearchHit


def table(uid, identifier, *, namespace="markets", time_indexed=False, schema="public"):
    return MetaTable(
        uid=uid, identifier=identifier, namespace=namespace, description=f"{identifier} rows",
        management_mode="external_registered", physical_schema=schema,
        physical_table_name=identifier, time_indexed=time_indexed, data_source_uid="source-1",
        data_source={"uid": "source-1", "class_type": "timescale"},
        columns=[MetaTableColumnPayload(name="price", data_type="float64", ordinal_position=2),
                 MetaTableColumnPayload(name="time_index", data_type="datetime", ordinal_position=1,
                                        description="UTC close")],
    )


TABLES = {
    "t-prices": table("t-prices", "bond_prices", time_indexed=True),
    "t-bonds": table("t-bonds", "bonds"),
    "t-quotes": table("t-quotes", "bond_quotes"),
    "t-issuers": table("t-issuers", "issuers"),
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


@pytest.fixture
def catalog(monkeypatch):
    searches, queries = [], []
    hits = {
        "bond prices": [("t-prices", ["price"]), ("t-quotes", [])],
        "sovereign debt": [("t-bonds", []), ("t-prices", ["price"])],
    }

    def search(cls, q, *, limit=20, **filters):
        searches.append((q, limit, filters))
        return TableSearchResult(q=q, semantic=q != "sovereign debt", hits=[
            TableSearchHit(table=TABLES[uid], score=1.0 / rank, matched_columns=columns)
            for rank, (uid, columns) in enumerate(hits.get(q, []), 1)])

    def get_by_uid(cls, uid, timeout=None, **filters):
        if uid not in TABLES:
            raise RuntimeError("MetaTable not found.")
        if cls is TimeIndexMetaTable:
            return SimpleNamespace(time_indexed_profile=SimpleNamespace(
                time_index_name="time_index", index_names=["time_index", "isin"], cadence="1d",
                earliest_index_value=datetime.datetime(2024, 1, 2),
                last_time_index_value=datetime.datetime(2026, 10, 3)))
        return TABLES[uid]

    def run_query(self, sql, *, max_rows=None, statement_timeout_ms=None, timeout=None):
        queries.append((self.uid, sql, max_rows, statement_timeout_ms))
        if "other_source" in sql:
            raise RuntimeError("409 data_source_not_selected_runtime")
        return {"ok": True, "results": [{"n": 3}], "truncated": False, "row_count": 1}

    monkeypatch.setattr(MetaTable, "search", classmethod(search))
    monkeypatch.setattr(MetaTable, "get_by_uid", classmethod(get_by_uid))
    monkeypatch.setattr(MetaTable, "get_schema_graph",
                        lambda self, **_: GRAPHS.get(self.uid, {"nodes": [], "edges": []}))
    monkeypatch.setattr(MetaTable, "run_query", run_query)
    monkeypatch.setattr(MetaTable, "iter_filter", classmethod(
        lambda cls, max_items=None, **filters: iter(list(TABLES.values())[:max_items])))
    return SimpleNamespace(searches=searches, queries=queries)


def test_deep_search_merges_phrases_and_describes_the_best_candidates(catalog):
    result = analyst.deep_search(["bond prices", " sovereign  debt ", "Bond Prices", "SOVEREIGN DEBT"],
                                 namespace="markets", describe=2)

    assert result["phrases"] == ["bond prices", "sovereign debt"]
    assert [q for q, _, _ in catalog.searches] == result["phrases"]
    assert all(filters == {"namespace": "markets"} for _, _, filters in catalog.searches)
    assert result["keyword_only_phrases"] == ["sovereign debt"]
    candidates = {c["uid"]: c for c in result["candidates"]}
    assert [c["uid"] for c in result["candidates"]][:2] == ["t-prices", "t-bonds"]
    assert candidates["t-prices"]["phrases"] == ["bond prices", "sovereign debt"]
    assert candidates["t-prices"]["matched_columns"] == ["price"]
    assert [d["uid"] for d in result["described"]] == ["t-prices", "t-bonds"]
    assert result["related"] == [
        {"table_uid": "t-issuers", "table": "public.issuers", "via": "t-prices"},
        {"table_uid": "t-trades", "table": "public.trades", "via": "t-prices"},
    ]


def test_deep_search_requires_one_to_six_phrases(catalog):
    with pytest.raises(ValueError):
        analyst.deep_search([" ", ""])
    with pytest.raises(ValueError):
        analyst.deep_search([f"phrase {n}" for n in range(7)])


def test_describe_table_reports_engine_time_coverage_and_keys_both_ways(catalog):
    detail = analyst.describe_table("t-prices")

    assert detail["physical_name"] == "public.bond_prices" and detail["engine"] == "timescale"
    assert [c["name"] for c in detail["columns"]] == ["time_index", "price"]
    assert detail["time_index"] == {"name": "time_index", "index_names": ["time_index", "isin"],
                                    "cadence": "1d", "earliest": "2024-01-02T00:00:00",
                                    "latest": "2026-10-03T00:00:00"}
    assert detail["foreign_keys"] == [{"columns": ["issuer_uid"], "table": "public.issuers",
                                       "table_uid": "t-issuers", "table_columns": ["uid"]}]
    assert detail["referenced_by"] == [{"columns": ["isin", "time_index"], "table": "public.trades",
                                        "table_uid": "t-trades", "table_columns": ["isin", "time_index"]}]
    assert analyst.describe_table("missing") == {"error": "MetaTable not found.", "table_uid": "missing"}


def test_run_sql_passes_limits_and_points_other_sources_to_preview_rows(catalog):
    result = analyst.run_sql("t-prices", "select count(*) as n from public.bond_prices", max_rows=10)

    assert result == {"data_source_uid": "source-1", "rows": [{"n": 3}], "row_count": 1,
                      "truncated": False, "max_rows": 10}
    assert catalog.queries[0][2:] == (10, 15000)
    failed = analyst.run_sql("t-prices", "select * from other_source")
    assert "data_source_not_selected_runtime" in failed["error"] and "preview_rows" in failed["hint"]
    for bad in ({"max_rows": 0}, {"max_rows": 1001}, {"statement_timeout_ms": 60001}):
        with pytest.raises(ValueError):
            analyst.run_sql("t-prices", "select 1", **bad)
    with pytest.raises(ValueError):
        analyst.run_sql("t-prices", "  ")


def test_list_tables_groups_by_namespace_and_reports_truncation(catalog):
    result = analyst.list_tables(limit=3)

    assert result["count"] == 3 and result["truncated"] is True
    assert [t["identifier"] for t in result["namespaces"]["markets"]] == ["bond_prices", "bonds", "bond_quotes"]


def test_preview_rows_bounds_the_read(catalog, monkeypatch):
    calls = []
    monkeypatch.setattr(MetaTable, "read_rows", lambda self, **kwargs: calls.append(kwargs) or {"rows": []})

    assert analyst.preview_rows("t-bonds", filters=[{"column": "isin", "value": "X"}], limit=5) == {"rows": []}
    assert calls == [{"columns": None, "filters": [{"column": "isin", "value": "X"}], "order_by": None, "limit": 5}]
    with pytest.raises(ValueError):
        analyst.preview_rows("t-bonds", limit=201)

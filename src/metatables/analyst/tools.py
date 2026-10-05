"""Read-only MetaTables analysis for the MetaTables Analyst agent (ADR 0019).

Every function returns JSON-ready data and reads only through the client, so the
caller's grants decide what it sees. API failures come back as ``{"error": ...}``
for the agent to read; invalid arguments raise ``ValueError``.
"""

from __future__ import annotations

from typing import Any

from metatables import models
from metatables.endpoint import get_api_url, pin_api_endpoint
from metatables.models import MetaTable, TimeIndexMetaTable

MAX_PHRASES = 6
MAX_LISTED_TABLES = 500
MAX_NAMESPACES = 500
MAX_SQL_ROWS = 1000
MAX_PREVIEW_ROWS = 200
NOT_SELECTED_RUNTIME = "data_source_not_selected_runtime"


def list_namespaces(search: str | None = None, *, limit: int = 100) -> dict[str, Any]:
    """List the namespaces you can see, with descriptions and the tables you can read in each."""
    limit = _bounded(limit, "limit", MAX_NAMESPACES)
    params = {"limit": limit, **({"search": search.strip()} if search and search.strip() else {})}
    try:
        page = _namespace_page(params)
    except Exception as exc:
        return _error(exc)
    namespaces = [
        {
            "name": item["name"],
            "description": item.get("description"),
            "relational_tables": item["relational_table_count"],
            "time_index_tables": item["time_index_table_count"],
        }
        for item in page["results"]
    ]
    return {"namespaces": namespaces, "count": page["count"], "truncated": page["count"] > len(namespaces)}


def list_tables(namespace: str | None = None, *, limit: int = 200) -> dict[str, Any]:
    """List the visible tables, optionally in one namespace, grouped by namespace."""
    limit = _bounded(limit, "limit", MAX_LISTED_TABLES)
    filters = {"namespace": namespace} if namespace else {}
    try:
        tables = list(MetaTable.iter_filter(max_items=limit + 1, **filters))
    except Exception as exc:
        return _error(exc)
    namespaces: dict[str, list[dict[str, Any]]] = {}
    for table in tables[:limit]:
        namespaces.setdefault(table.namespace or "", []).append(_summary(table))
    return {"namespaces": namespaces, "count": min(len(tables), limit), "truncated": len(tables) > limit}


def deep_search(
    phrases: list[str],
    *,
    namespace: str | None = None,
    per_phrase: int = 10,
    describe: int = 5,
) -> dict[str, Any]:
    """Search with several phrasings, merge the hits and describe the best candidates.

    Each phrase is one ``MetaTable.search``. A table keeps its best rank, every
    phrase that found it and every matched column. The top ``describe``
    candidates are described in full, and the tables their foreign keys connect
    to are listed as ``related`` so join partners surface even when no phrase
    matched them.
    """
    unique: dict[str, str] = {}
    for phrase in phrases or []:
        phrase = " ".join(str(phrase).split())
        if phrase:
            unique.setdefault(phrase.lower(), phrase)
    cleaned = list(unique.values())
    if not cleaned:
        raise ValueError("Give at least one search phrase.")
    if len(cleaned) > MAX_PHRASES:
        raise ValueError(f"Give at most {MAX_PHRASES} search phrases.")
    per_phrase = _bounded(per_phrase, "per_phrase", 20)
    describe = _bounded(describe, "describe", 10)
    filters = {"namespace": namespace} if namespace else {}

    merged: dict[str, dict[str, Any]] = {}
    keyword_only = []
    for phrase in cleaned:
        try:
            result = MetaTable.search(phrase, limit=per_phrase, **filters)
        except Exception as exc:
            return _error(exc, phrase=phrase)
        if not result.semantic:
            keyword_only.append(phrase)
        for rank, hit in enumerate(result.hits, 1):
            entry = merged.setdefault(hit.table.uid, {
                **_summary(hit.table), "best_rank": rank, "score": hit.score,
                "phrases": [], "matched_columns": [],
            })
            entry["best_rank"] = min(entry["best_rank"], rank)
            entry["score"] = max(entry["score"], hit.score)
            entry["phrases"].append(phrase)
            entry["matched_columns"] += [c for c in hit.matched_columns if c not in entry["matched_columns"]]

    candidates = sorted(merged.values(), key=lambda c: (c["best_rank"], -len(c["phrases"]), -c["score"]))
    described, related = [], {}
    for candidate in candidates[:describe]:
        detail = describe_table(candidate["uid"])
        if "error" in detail:
            candidate["describe_error"] = detail["error"]
            continue
        described.append(detail)
        for link in detail["foreign_keys"] + detail["referenced_by"]:
            uid = link.get("table_uid")
            if uid and uid not in merged and uid not in related:
                related[uid] = {"table_uid": uid, "table": link.get("table"), "via": candidate["uid"]}

    return {
        "phrases": cleaned,
        "keyword_only_phrases": keyword_only,
        "candidates": candidates,
        "described": described,
        "related": list(related.values()),
    }


def describe_table(table_uid: str) -> dict[str, Any]:
    """Return what a query needs: physical name, engine, columns, time index and keys."""
    try:
        table = MetaTable.get_by_uid(str(table_uid))
        graph = table.get_schema_graph(depth=1, include_incoming=True)
        profile = None
        if table.time_indexed:
            profile = TimeIndexMetaTable.get_by_uid(str(table_uid)).time_indexed_profile
    except Exception as exc:
        return _error(exc, table_uid=str(table_uid))
    source = table.data_source
    return {
        **_summary(table),
        "labels": list(table.labels),
        "data_source_uid": table.data_source_uid,
        "engine": getattr(source, "class_type", None),
        "columns": [
            {
                "name": column.name,
                "type": column.backend_type or column.data_type,
                "logical_name": column.logical_name,
                "label": column.label,
                "description": column.description,
                "nullable": column.nullable,
                "primary_key": column.primary_key,
            }
            for column in sorted(table.columns, key=lambda c: c.ordinal_position)
        ],
        "time_index": None if profile is None else {
            "name": profile.time_index_name,
            "index_names": list(profile.index_names or []),
            "cadence": profile.cadence,
            "earliest": _iso(profile.earliest_index_value),
            "latest": _iso(profile.last_time_index_value),
        },
        **_keys(table.uid, graph),
    }


def run_sql(
    table_uid: str,
    sql: str,
    *,
    max_rows: int = 200,
    statement_timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Run read-only SQL on the DataSource of ``table_uid`` under the caller's grants."""
    max_rows = _bounded(max_rows, "max_rows", MAX_SQL_ROWS)
    statement_timeout_ms = _bounded(statement_timeout_ms, "statement_timeout_ms", 60000)
    if not str(sql or "").strip():
        raise ValueError("sql is required.")
    try:
        table = MetaTable.get_by_uid(str(table_uid))
        result = table.run_query(sql, max_rows=max_rows, statement_timeout_ms=statement_timeout_ms)
    except Exception as exc:
        if NOT_SELECTED_RUNTIME in str(exc):
            return _error(exc, hint="SQL runs only on the selected runtime DataSource; use preview_rows for this table.")
        return _error(exc)
    return {
        "data_source_uid": table.data_source_uid,
        "rows": result.get("results", []),
        "row_count": result.get("row_count"),
        "truncated": result.get("truncated"),
        "max_rows": max_rows,
    }


def preview_rows(
    table_uid: str,
    *,
    columns: list[str] | None = None,
    filters: list[dict[str, Any]] | None = None,
    order_by: list[dict[str, Any]] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read rows without SQL, for tables on any granted DataSource."""
    limit = _bounded(limit, "limit", MAX_PREVIEW_ROWS)
    try:
        table = MetaTable.get_by_uid(str(table_uid))
        return table.read_rows(columns=columns, filters=filters, order_by=order_by, limit=limit)
    except Exception as exc:
        return _error(exc, table_uid=str(table_uid))


@pin_api_endpoint
def _namespace_page(params: dict[str, Any]) -> dict[str, Any]:
    payload = {"params": params}
    response = models.make_request(
        s=MetaTable.build_session(), loaders=MetaTable.LOADERS, r_type="GET",
        url=f"{get_api_url().rstrip('/')}/namespaces/", payload=payload,
    )
    if response.status_code != 200:
        models.raise_for_response(response, payload=payload)
    return response.json()


def _summary(table: MetaTable) -> dict[str, Any]:
    name = ".".join(part for part in (table.physical_schema, table.physical_table_name) if part)
    return {
        "uid": table.uid,
        "identifier": table.identifier,
        "namespace": table.namespace,
        "physical_name": name,
        "time_indexed": bool(table.time_indexed),
        "description": table.description,
    }


def _keys(uid: str, graph: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Split the schema graph's edges at ``uid`` into its own keys and the keys pointing at it.

    In both lists ``columns`` are this table's columns and ``table`` is the other table.
    """
    names = {
        node["uid"]: ".".join(p for p in (node.get("physical_schema"), node.get("physical_table_name")) if p)
        for node in graph.get("nodes", [])
    }
    keys: dict[str, list[dict[str, Any]]] = {"foreign_keys": [], "referenced_by": []}
    for edge in graph.get("edges", []):
        if edge["source_uid"] == uid:
            keys["foreign_keys"].append({
                "columns": edge["source_columns"], "table": names.get(edge["target_uid"]),
                "table_uid": edge["target_uid"], "table_columns": edge["target_columns"],
            })
        if edge["target_uid"] == uid:
            keys["referenced_by"].append({
                "columns": edge["target_columns"], "table": names.get(edge["source_uid"]),
                "table_uid": edge["source_uid"], "table_columns": edge["source_columns"],
            })
    return keys


def _bounded(value: int, name: str, maximum: int) -> int:
    value = int(value)
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}.")
    return value


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _error(exc: Exception, **context: Any) -> dict[str, Any]:
    return {"error": str(exc) or type(exc).__name__, **context}

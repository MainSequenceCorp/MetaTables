"""The MetaTables Analyst's read tools over the API's REST contracts (ADR 0019, ADR 0021).

Each tool takes ``api(method, path, *, params=None, json=None)``, which returns the
response JSON of one API call and raises on any other status. The local Analyst
passes one that calls the API through the client; the hosted API's MCP endpoint
passes one that calls its own routes under the same caller, so the caller's grants
decide what every tool sees. API failures come back as ``{"error": ...}`` for the
model to read; invalid arguments raise ``ValueError``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

MAX_PHRASES = 6
MAX_LISTED_TABLES = 500
MAX_NAMESPACES = 500
MAX_SQL_ROWS = 1000
MAX_PREVIEW_ROWS = 200
MAX_PRODUCERS = 100
NOT_SELECTED_RUNTIME = "data_source_not_selected_runtime"

Api = Callable[..., Any]


def list_namespaces(api: Api, search: str | None = None, *, limit: int = 100) -> dict[str, Any]:
    """List the namespaces you can see, with descriptions and the tables you can read in each."""
    limit = _bounded(limit, "limit", MAX_NAMESPACES)
    params = {"limit": limit, **({"search": search.strip()} if search and search.strip() else {})}
    try:
        page = api("GET", "/namespaces/", params=params)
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


def list_tables(api: Api, namespace: str | None = None, *, limit: int = 200) -> dict[str, Any]:
    """List the visible tables, optionally in one namespace, grouped by namespace.

    A table in several namespaces appears under each of them and is counted once.
    """
    limit = _bounded(limit, "limit", MAX_LISTED_TABLES)
    path, params = "/meta-tables/", {"limit": limit + 1, **({"namespace": namespace} if namespace else {})}
    tables: list[dict[str, Any]] = []
    try:
        while path and len(tables) <= limit:
            page = api("GET", path, params=params)
            tables += page["results"]
            path, params = _next_path(page.get("next")), None
    except Exception as exc:
        return _error(exc)
    namespaces: dict[str, list[dict[str, Any]]] = {}
    for table in tables[:limit]:
        summary = _summary(table)
        # Asked for one namespace, the answer has that group only.
        for name in ([namespace] if namespace else summary["namespaces"] or [""]):
            namespaces.setdefault(name, []).append(summary)
    return {"namespaces": namespaces, "count": min(len(tables), limit), "truncated": len(tables) > limit}


def deep_search(
    api: Api,
    phrases: list[str] | None = None,
    *,
    question: str | None = None,
    per_phrase: int = 10,
    describe: int = 5,
) -> dict[str, Any]:
    """Find tables through Auto Ontology, merge the hits and describe the best candidates.

    Each phrase is one search: it finds tables whose name, column, description, business
    term or synonym contains the phrase. ``question`` asks Auto Ontology to write SQL
    for a plain-language question; the tables that SQL reads join the candidates and
    the SQL is returned to run with ``run_sql``. The top ``describe`` candidates are
    described in full, and the tables their foreign keys connect to are listed as
    ``related``. A deployment without Auto Ontology answers with an error that says so.
    """
    unique: dict[str, str] = {}
    for phrase in phrases or []:
        phrase = " ".join(str(phrase).split())
        if phrase:
            unique.setdefault(phrase.lower(), phrase)
    cleaned = list(unique.values())
    question = " ".join(str(question or "").split())
    if not cleaned and not question:
        raise ValueError("Give at least one search phrase or a question.")
    if len(cleaned) > MAX_PHRASES:
        raise ValueError(f"Give at most {MAX_PHRASES} search phrases.")
    per_phrase = _bounded(per_phrase, "per_phrase", 20)
    describe = _bounded(describe, "describe", 10)

    merged: dict[str, dict[str, Any]] = {}

    def candidate(table: dict[str, Any], rank: int) -> dict[str, Any]:
        entry = merged.setdefault(table["uid"], {
            **_summary(table), "best_rank": rank, "phrases": [], "matched_columns": [], "terms": [],
        })
        entry["best_rank"] = min(entry["best_rank"], rank)
        return entry

    for phrase in cleaned:
        try:
            result = api("GET", "/ontology/search/", params={"q": phrase, "limit": per_phrase})
        except Exception as exc:
            return _error(exc, phrase=phrase)
        for rank, hit in enumerate(result["results"], 1):
            entry = candidate(hit["table"], rank)
            entry["phrases"].append(phrase)
            entry["matched_columns"] += [c for c in hit["matched_columns"] if c not in entry["matched_columns"]]
            entry["terms"] += [term["name"] for term in hit["terms"] if term["name"] not in entry["terms"]]

    answer = None
    if question:
        try:
            answer = api("GET", "/ontology/deep-search/", params={"question": question})
        except Exception as exc:
            return _error(exc, question=question)
        for table in answer["tables"]:
            candidate(table, 1)["from_question"] = True

    candidates = sorted(merged.values(), key=lambda c: (c["best_rank"], -len(c["phrases"])))
    described, related = [], {}
    for entry in candidates[:describe]:
        detail = describe_table(api, entry["uid"])
        if "error" in detail:
            entry["describe_error"] = detail["error"]
            continue
        described.append(detail)
        for link in detail["foreign_keys"] + detail["referenced_by"]:
            uid = link.get("table_uid")
            if uid and uid not in merged and uid not in related:
                related[uid] = {"table_uid": uid, "table": link.get("table"), "via": entry["uid"]}

    return {
        "phrases": cleaned,
        "question": question or None,
        "sql": answer["sql"] if answer else None,
        "candidates": candidates,
        "described": described,
        "related": list(related.values()),
    }


def describe_table(api: Api, table_uid: str) -> dict[str, Any]:
    """Return what a query needs: physical name, engine, columns, time index and keys."""
    try:
        table = api("GET", f"/meta-tables/{table_uid}/")
        graph = api("GET", f"/meta-tables/{table_uid}/schema-graph",
                    params={"depth": 1, "include_incoming": "true"})
    except Exception as exc:
        return _error(exc, table_uid=str(table_uid))
    profile = table.get("time_indexed_profile") if table.get("time_indexed") else None
    return {
        **_summary(table),
        "labels": list(table.get("labels") or []),
        "data_source_uid": table.get("data_source_uid"),
        "engine": (table.get("data_source") or {}).get("class_type"),
        "columns": [
            {
                "name": column["name"],
                "type": column.get("backend_type") or column.get("data_type"),
                "logical_name": column.get("logical_name"),
                "label": column.get("label"),
                "description": column.get("description"),
                "nullable": column.get("nullable"),
                "primary_key": column.get("primary_key"),
                # Encrypted in the application process (ADR 0025): SQL sees envelopes only.
                **({"encrypted": True, "encryption_secret": column["encryption"].get("secret"),
                    "note": "Values are encrypted; SQL cannot read, filter or compare them."}
                   if isinstance(column.get("encryption"), dict) and column["encryption"].get("secret") else {}),
            }
            for column in sorted(table.get("columns") or [], key=lambda c: c.get("ordinal_position") or 0)
        ],
        "time_index": None if not profile else {
            "name": profile.get("time_index_name"),
            "index_names": list(profile.get("index_names") or []),
            "cadence": profile.get("cadence"),
            "earliest": profile.get("earliest_index_value"),
            "latest": profile.get("last_time_index_value"),
        },
        **_keys(str(table["uid"]), graph),
    }


def list_table_producers(api: Api, table_uid: str, *, limit: int = 50) -> dict[str, Any]:
    """List the registered producers of a time-index table and the branch each declared.

    ``code_repository_branch_uid`` is the branch the SDK reported when the producer was
    first registered, or None. It is declared provenance: not proof that the producer
    runs, nor that the branch's project owns the table.
    """
    limit = _bounded(limit, "limit", MAX_PRODUCERS)
    try:
        table = api("GET", f"/meta-tables/{table_uid}/")
        identity = {"table_uid": str(table["uid"]), "identifier": table.get("identifier")}
        if not table.get("time_indexed"):
            return {**identity, "supported": False, "producers": [],
                    "reason": "Only time-index tables have registered producers."}
        page = api("GET", f"/meta-tables/{table_uid}/updates", params={"limit": limit})
    except Exception as exc:
        return _error(exc, table_uid=str(table_uid))
    producers = [
        {
            "uid": row["uid"],
            "update_hash": row["update_hash"],
            "code_repository_branch_uid": row.get("code_repository_branch_uid"),
            "source_code": row.get("table_updater_source_code"),
            "source_code_git_hash": row.get("table_updater_source_code_git_hash"),
            "labels": list(row.get("labels") or []),
        }
        for row in page["results"]
    ]
    return {**identity, "supported": True, "producers": producers,
            "count": page["count"], "truncated": page["count"] > len(producers)}


def run_sql(
    api: Api,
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
        table = api("GET", f"/meta-tables/{table_uid}/")
        result = api("POST", "/meta-tables/run-query/", json={
            "sql": str(sql).strip(), "data_source_uid": str(table["data_source_uid"]),
            "limits": {"max_rows": max_rows, "statement_timeout_ms": statement_timeout_ms},
        })
    except Exception as exc:
        if NOT_SELECTED_RUNTIME in str(exc):
            return _error(exc, hint="SQL runs only on the selected runtime DataSource; use preview_rows for this table.")
        return _error(exc)
    return {
        "data_source_uid": table["data_source_uid"],
        "rows": result.get("results", []),
        "row_count": result.get("row_count"),
        "truncated": result.get("truncated"),
        "max_rows": max_rows,
    }


def preview_rows(
    api: Api,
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
        return api("POST", f"/meta-tables/{table_uid}/read/", json={
            "columns": columns, "filters": filters or [], "order_by": order_by or [],
            "limit": limit, "offset": 0, "statement_timeout_ms": 15000,
        })
    except Exception as exc:
        return _error(exc, table_uid=str(table_uid))


@dataclass(frozen=True)
class Tool:
    name: str
    label: str
    description: str
    parameters: dict[str, Any]
    function: Callable[..., dict[str, Any]]
    # How long the tool may run: one or two API calls, each bounded at 120 s by the MCP
    # adapter. Agents read it from the tool list and wait this long (ms-tau-sdk 2.0.9).
    timeout_seconds: int = 120


_TABLE_UID = {"type": "string", "description": "Public uid of the table, as returned by deep_search or list_tables."}
_NAMESPACE = {"type": "string", "description": "Restrict to one namespace."}

TOOLS: tuple[Tool, ...] = (
    Tool(
        "deep_search", "Deep search",
        "Find the tables that answer a question, through Auto Ontology. Give 3-6 short "
        "phrases, each a word or name that may appear in a table name, a column name, a "
        "description or a business term (a phrase matches as written, not by meaning). "
        "Add the question in plain language to get the SQL Auto Ontology writes for it, "
        "which takes tens of seconds. Returns merged candidates with matched columns and "
        "terms, full descriptions of the best ones, tables related through foreign keys, "
        "and that SQL to run with run_sql. Call it before any SQL. If it reports "
        "ontology_not_deployed, tell the person and browse with list_tables.",
        {
            "type": "object",
            "properties": {
                "phrases": {"type": "array", "items": {"type": "string"}, "maxItems": 6},
                "question": {"type": "string", "description": "The question in plain language."},
                "per_phrase": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                "describe": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            },
            "additionalProperties": False,
        },
        deep_search,
        # Up to six searches plus two calls per described table; the platform's
        # request timeout (300 s) bounds it.
        timeout_seconds=300,
    ),
    Tool(
        "describe_table", "Describe table",
        "Describe one table: physical name, database engine, columns with types and "
        "descriptions, time index with its covered range, and foreign keys in both directions.",
        {
            "type": "object",
            "properties": {"table_uid": _TABLE_UID},
            "required": ["table_uid"],
            "additionalProperties": False,
        },
        describe_table,
    ),
    Tool(
        "list_table_producers", "List table producers",
        "List the registered producers (updaters) of one time-index table, with the code "
        "repository branch each declared when it was first registered "
        "(code_repository_branch_uid, null when none was recorded). The branch is declared, "
        "not proof that a producer runs or that its project owns the table; resolve it to a "
        "project only through platform reads you are allowed to make. Zero producers does "
        "not mean nobody writes the table.",
        {
            "type": "object",
            "properties": {
                "table_uid": _TABLE_UID,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
            "required": ["table_uid"],
            "additionalProperties": False,
        },
        list_table_producers,
    ),
    Tool(
        "list_namespaces", "List namespaces",
        "List the namespaces you can see, with their descriptions and how many tables you "
        "can read in each. Use it to see what data areas exist before browsing or searching.",
        {
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "Part of a namespace name."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "additionalProperties": False,
        },
        list_namespaces,
    ),
    Tool(
        "list_tables", "List tables",
        "List the tables you can read, grouped by namespace. A table in several namespaces "
        "appears under each. Use it to browse; use deep_search to answer a question.",
        {
            "type": "object",
            "properties": {
                "namespace": _NAMESPACE,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
            },
            "additionalProperties": False,
        },
        list_tables,
    ),
    Tool(
        "run_sql", "Run SQL",
        "Run one read-only SQL query on the DataSource of table_uid, written in that "
        "DataSource's dialect with physical table names. The database enforces your read "
        "grants and refuses writes. Aggregate or limit the query; results stop at max_rows.",
        {
            "type": "object",
            "properties": {
                "table_uid": _TABLE_UID,
                "sql": {"type": "string"},
                "max_rows": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
                "statement_timeout_ms": {"type": "integer", "minimum": 1, "maximum": 60000, "default": 15000},
            },
            "required": ["table_uid", "sql"],
            "additionalProperties": False,
        },
        run_sql,
    ),
    Tool(
        "preview_rows", "Preview rows",
        "Read rows of one table without SQL. Use it for tables whose DataSource does not "
        "accept SQL (run_sql says so) or to look at sample rows.",
        {
            "type": "object",
            "properties": {
                "table_uid": _TABLE_UID,
                "columns": {"type": "array", "items": {"type": "string"}},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "operator": {"enum": ["eq", "ne", "lt", "le", "gt", "ge", "in", "is_null"]},
                            "value": {},
                        },
                        "required": ["column"],
                        "additionalProperties": False,
                    },
                },
                "order_by": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "direction": {"enum": ["asc", "desc"]},
                        },
                        "required": ["column"],
                        "additionalProperties": False,
                    },
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["table_uid"],
            "additionalProperties": False,
        },
        preview_rows,
    ),
)


def _summary(table: dict[str, Any]) -> dict[str, Any]:
    name = ".".join(part for part in (table.get("physical_schema"), table.get("physical_table_name")) if part)
    return {
        "uid": table["uid"],
        "identifier": table.get("identifier"),
        "namespaces": [item["name"] for item in table.get("namespaces") or []],
        "physical_name": name,
        "time_indexed": bool(table.get("time_indexed")),
        "description": table.get("description"),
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


def _next_path(url: str | None) -> str | None:
    """Keep only the path and query of a pagination link; the API's host is the caller's."""
    if not url:
        return None
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _bounded(value: int, name: str, maximum: int) -> int:
    value = int(value)
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}.")
    return value


def _error(exc: Exception, **context: Any) -> dict[str, Any]:
    return {"error": str(exc) or type(exc).__name__, **context}

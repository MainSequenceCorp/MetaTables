"""Tau adapter for the MetaTables Analyst tools (ADR 0019, ADR 0020).

The tools live in ``metatables.analyst``; this module only declares their schemas,
runs hosted tools for the person the turn serves, and returns their JSON results.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

from ms_tau_sdk import current_requester, platform_client
from ms_tau_sdk.settings import get_settings
from tau_agent.messages import TextContent
from tau_agent.tools import AgentTool, AgentToolResult

from metatables import analyst

logger = logging.getLogger("metatables.analyst.tools")

TABLE_UID = {"type": "string", "description": "Public uid of the table, as returned by deep_search or list_tables."}
NAMESPACE = {"type": "string", "description": "Restrict to one namespace."}

TOOLS: list[tuple[str, str, str, dict[str, Any], Callable[..., dict[str, Any]]]] = [
    (
        "deep_search",
        "Deep search",
        "Find the tables that answer a question. Give 3-6 short English noun phrases that "
        "describe the data in different words (synonyms, column-level terms, the business "
        "concept). Returns merged candidates with matched columns, full descriptions of the "
        "best ones, and tables related to them through foreign keys. Call it before any SQL.",
        {
            "type": "object",
            "properties": {
                "phrases": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6},
                "namespace": NAMESPACE,
                "per_phrase": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                "describe": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            },
            "required": ["phrases"],
            "additionalProperties": False,
        },
        analyst.deep_search,
    ),
    (
        "describe_table",
        "Describe table",
        "Describe one table: physical name, database engine, columns with types and "
        "descriptions, time index with its covered range, and foreign keys in both directions.",
        {
            "type": "object",
            "properties": {"table_uid": TABLE_UID},
            "required": ["table_uid"],
            "additionalProperties": False,
        },
        analyst.describe_table,
    ),
    (
        "list_namespaces",
        "List namespaces",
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
        analyst.list_namespaces,
    ),
    (
        "list_tables",
        "List tables",
        "List the tables you can read, grouped by namespace. Use it to browse; use "
        "deep_search to answer a question.",
        {
            "type": "object",
            "properties": {
                "namespace": NAMESPACE,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
            },
            "additionalProperties": False,
        },
        analyst.list_tables,
    ),
    (
        "run_sql",
        "Run SQL",
        "Run one read-only SQL query on the DataSource of table_uid, written in that "
        "DataSource's dialect with physical table names. The database enforces your read "
        "grants and refuses writes. Aggregate or limit the query; results stop at max_rows.",
        {
            "type": "object",
            "properties": {
                "table_uid": TABLE_UID,
                "sql": {"type": "string"},
                "max_rows": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
                "statement_timeout_ms": {"type": "integer", "minimum": 1, "maximum": 60000, "default": 15000},
            },
            "required": ["table_uid", "sql"],
            "additionalProperties": False,
        },
        analyst.run_sql,
    ),
    (
        "preview_rows",
        "Preview rows",
        "Read rows of one table without SQL. Use it for tables whose DataSource does not "
        "accept SQL (run_sql says so) or to look at sample rows.",
        {
            "type": "object",
            "properties": {
                "table_uid": TABLE_UID,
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
        analyst.preview_rows,
    ),
]


NOBODY_SERVED = "I read MetaTables only with the access of the person I am answering. Ask me in your own conversation."
ACCESS_ENDED = "Your access for this request ended. Please ask again."


def _local_mode() -> bool:
    return get_settings().local_mode


def _adapter(name: str, function: Callable[..., dict[str, Any]]):
    async def execute(tool_call_id, arguments: Mapping[str, Any], signal=None, on_update=None):
        del tool_call_id, on_update
        if signal is not None and signal.is_cancelled():
            return AgentToolResult(content=[TextContent(text="Cancelled.")], details={"is_error": True})
        try:
            if _local_mode():
                # The local Analyst runs as the developer who started it.
                result = await asyncio.to_thread(function, **dict(arguments))
            elif current_requester() is None:
                # Hosted, it reads only as the person it serves (ADR 0020), never as itself.
                result = {"error": NOBODY_SERVED}
            else:
                result = await analyst.call_for_requester(
                    platform_client(delegation="required"), function, dict(arguments))
        except PermissionError:
            result = {"error": ACCESS_ENDED}
        except (TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        except Exception as exc:
            logger.exception("%s failed", name)
            result = {"error": f"{name} failed: {type(exc).__name__}"}
        return AgentToolResult(
            content=[TextContent(text=json.dumps(result, default=str))],
            details={"is_error": "error" in result},
        )

    return execute


def setup(tau) -> None:
    for name, label, description, parameters, function in TOOLS:
        tau.register_tool(
            AgentTool(
                name=name,
                label=label,
                description=description,
                parameters=parameters,
                execute_fn=_adapter(name, function),
            )
        )

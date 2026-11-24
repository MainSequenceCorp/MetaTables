"""Tau adapter for the local MetaTables Analyst (ADR 0019, ADR 0021).

The read tools live in ``metatables.analyst.analysis``. A hosted Analyst reaches them through
the MetaTables API's MCP endpoint, which the platform connects for each turn, so this
extension registers them only in a local ``ms-tau`` session, where Tau connects no MCP
application and the tools call the local API as the developer who started it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping

from ms_tau_sdk.settings import get_settings
from tau_agent.messages import TextContent
from tau_agent.tools import AgentTool, AgentToolResult

from metatables.analyst import local
from metatables.analyst.analysis import TOOLS, Tool

logger = logging.getLogger("metatables.analyst.tools")


def _local_mode() -> bool:
    return get_settings().local_mode


def _adapter(tool: Tool):
    async def execute(tool_call_id, arguments: Mapping[str, object], signal=None, on_update=None):
        del tool_call_id, on_update
        if signal is not None and signal.is_cancelled():
            return AgentToolResult(content=[TextContent(text="Cancelled.")], details={"is_error": True})
        try:
            result = await asyncio.to_thread(tool.function, local.local_api, **dict(arguments))
        except (TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        except Exception as exc:
            logger.exception("%s failed", tool.name)
            result = {"error": f"{tool.name} failed: {type(exc).__name__}"}
        return AgentToolResult(
            content=[TextContent(text=json.dumps(result, default=str))],
            details={"is_error": "error" in result},
        )

    return execute


def setup(tau) -> None:
    if not _local_mode():
        return
    for tool in TOOLS:
        tau.register_tool(
            AgentTool(
                name=tool.name,
                label=tool.label,
                description=tool.description,
                parameters=tool.parameters,
                execute_fn=_adapter(tool),
            )
        )

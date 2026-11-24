"""The MetaTables read tools over MCP at ``/mcp`` on the hosted API (ADR 0021).

The tools are the Analyst's (``metatables.analyst.analysis``). A tool's API calls run against
this application's own routes, in process, carrying the caller assertion of the MCP
request: the SDK verifies the same caller, or the person it works for, and each route
authorizes exactly as it does over REST. Nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlencode

from mainsequence.server.caller_assertions import ASSERTION_HEADER
from mainsequence.server.fastapi import install_mcp
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from metatables.analyst.analysis import TOOLS

INSTRUCTIONS = (
    "Find, explain and query the MetaTables you can read. Start with deep_search, describe "
    "the tables you use, and query with run_sql, which is read-only."
)
# Bounds one in-process call; a SQL statement stops after at most 60 seconds.
CALL_TIMEOUT_SECONDS = 120
# Where an Agent reads how long a tool may run (ms-tau-sdk 2.0.9, its ADR 0022).
TIMEOUT_META_KEY = "mainsequence.ai/timeout-seconds/v1"


class ApiCallError(RuntimeError):
    """An in-process API call answered with an error status."""


def install_metatables_mcp(app) -> None:
    """Serve the read tools at ``/mcp``; request identity must already be installed."""
    tools = {tool.name: tool for tool in TOOLS}

    async def list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=tool.name, title=tool.label, description=tool.description,
                       input_schema=tool.parameters, meta={TIMEOUT_META_KEY: tool.timeout_seconds})
            for tool in TOOLS
        ])

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        tool = tools.get(params.name)
        if tool is None:
            raise ValueError(f"Unknown tool: {params.name}.")
        arguments: dict[str, Any] = dict(params.arguments or {})
        assertion = ctx.request.headers.get(ASSERTION_HEADER)
        loop = asyncio.get_running_loop()

        def api(method: str, path: str, *, params: dict | None = None, json: Any = None) -> Any:
            call = _call(app, assertion, method, path, params, json)
            return asyncio.run_coroutine_threadsafe(call, loop).result(CALL_TIMEOUT_SECONDS)

        try:
            # The loop's executor, not the route threads: this thread waits for route
            # calls that need route threads (ADR 0022).
            result = await asyncio.to_thread(tool.function, api, **arguments)
        except (TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, default=str))],
            is_error="error" in result,
        )

    server = Server("MetaTables", instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)
    manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)
    install_mcp(app, manager.handle_request, lifespan=manager.run)


async def _call(app, assertion: str | None, method: str, path: str, params: dict | None, body: Any) -> Any:
    """Send one request through the whole application, as a REST client would."""
    path, _, query = path.partition("?")
    if params:
        query = "&".join(part for part in (query, urlencode(params, doseq=True)) if part)
    content = b"" if body is None else json.dumps(body, default=str).encode()
    headers = [(b"host", b"metatables.mcp"), (b"accept", b"application/json")]
    if assertion:
        headers.append((ASSERTION_HEADER.lower().encode(), assertion.encode("latin-1")))
    if body is not None:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(content)).encode())]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": headers, "client": ("127.0.0.1", 0), "server": ("metatables.mcp", 80),
    }
    status, chunks, finished, delivered = 500, [], asyncio.Event(), False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": content, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                finished.set()

    try:
        await app(scope, receive, send)
    finally:
        finished.set()
    data = json.loads(b"".join(chunks) or b"null")
    if not 200 <= status < 300:
        detail = data.get("detail") if isinstance(data, dict) else data
        raise ApiCallError(f"HTTP {status}: {detail}")
    return data

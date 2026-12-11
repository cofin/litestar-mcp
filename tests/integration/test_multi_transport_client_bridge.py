"""End-to-end integration tests bridging multi-transport MCP clients and ClientGroup into AgentRuntime."""

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from litestar import Litestar, Request, Response, get, post
from litestar.response import Stream

from litestar_mcp.agent.bridges.mcp import discover_mcp_tools, mcp_to_tools
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.content import MCPToolResult
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transports.base import MCPClientTransport
from litestar_mcp.mcp.transports.group import ClientGroup
from litestar_mcp.mcp.transports.legacy_sse import LegacySSEClientTransport
from litestar_mcp.mcp.transports.stdio import StdioClientTransport, StdioServerCommandPolicy
from litestar_mcp.mcp.transports.streamable_http import StreamableHTTPTransport

_STDIO_STUB_SCRIPT = """
import json
import sys

initialized_seen = False


def send(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if "id" not in msg:
        if method == "notifications/initialized":
            initialized_seen = True
        continue

    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2025-11-25"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "stdio-bridge-stub", "version": "1.0.0"},
                },
            }
        )
    elif method == "tools/list":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "add",
                            "title": "Stdio Add",
                            "description": "Add two integers over stdio.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "left": {"type": "integer"},
                                    "right": {"type": "integer"},
                                },
                                "required": ["left", "right"],
                            },
                            "outputSchema": {
                                "type": "object",
                                "properties": {
                                    "source": {"type": "string"},
                                    "sum": {"type": "integer"},
                                },
                            },
                            "annotations": {"readOnlyHint": True},
                            "icons": [{"src": "https://example.com/stdio.svg"}],
                            "_meta": {"ui": {"visibility": ["model", "app"]}},
                        },
                        {
                            "name": "app_panel",
                            "title": "Stdio App Panel",
                            "description": "App-only stdio tool.",
                            "inputSchema": {"type": "object", "properties": {}},
                            "_meta": {"ui": {"visibility": ["app"]}},
                        },
                        {
                            "name": "fail",
                            "description": "Return an MCP tool error over stdio.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"reason": {"type": "string"}},
                                "required": ["reason"],
                            },
                        },
                        {
                            "name": "state",
                            "description": "Return stdio handshake state.",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                    ]
                },
            }
        )
    elif method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "add":
            total = int(arguments["left"]) + int(arguments["right"])
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "structuredContent": {"source": "stdio", "sum": total},
                        "content": [{"type": "text", "text": str(total)}],
                    },
                }
            )
        elif name == "app_panel":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "stdio-app-only"}]},
                }
            )
        elif name == "fail":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "stdio-boom: " + str(arguments.get("reason", ""))}],
                    },
                }
            )
        elif name == "state":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"structuredContent": {"initialized": initialized_seen}},
                }
            )
        else:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown tool"}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method"}})
"""


def _write_stdio_stub(tmp_path: Path) -> Path:
    """Write the stdio MCP stub server script into `tmp_path` and return its path."""
    script_path = tmp_path / "multi_transport_stdio_stub.py"
    script_path.write_text(_STDIO_STUB_SCRIPT, encoding="utf-8")
    return script_path


def _build_http_mcp_server() -> MCP:
    """Build a live in-process Litestar `MCP` Streamable HTTP server for bridge integration tests."""
    server = MCP("http-bridge-server")

    @server.tool(
        "echo",
        title="HTTP Echo",
        output_schema=True,
        icons=[{"src": "https://example.com/http.svg"}],
        meta={"ui": {"visibility": ["model", "app"]}},
        opt={"mcp_annotations": {"readOnlyHint": True, "idempotentHint": True}},
    )
    async def echo(message: str) -> dict[str, Any]:
        """Echo `message` with a Streamable HTTP source tag."""
        return {"source": "http", "message": message}

    @server.tool(
        "app_panel",
        title="HTTP App Panel",
        meta={"ui": {"visibility": ["app"]}},
    )
    async def app_panel() -> str:
        """Return app-only HTTP panel text."""
        return "http-app-only"

    @server.tool("fail")
    async def fail(reason: str) -> MCPToolResult:
        """Return an MCP `isError: true` payload from Streamable HTTP."""
        return MCPToolResult(
            content=[{"type": "text", "text": f"http-boom: {reason}"}],
            is_error=True,
        )

    return server


class _LegacySSEServerState:
    """Session state for the in-process legacy `/sse` plus `POST /messages` test server."""

    def __init__(self) -> None:
        self.sessions: dict[str, asyncio.Queue[tuple[str, str] | None]] = {}
        self.initialize_count = 0
        self.initialized_notifications = 0
        self.disconnected = asyncio.Event()


def _legacy_sse_tools_descriptor_list() -> list[dict[str, Any]]:
    """Return tool descriptors advertised by the in-process legacy SSE server."""
    return [
        {
            "name": "ping",
            "title": "SSE Ping",
            "description": "Ping over legacy SSE.",
            "inputSchema": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
            "outputSchema": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "pong": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": True},
            "icons": [{"src": "https://example.com/sse.svg"}],
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {
            "name": "app_panel",
            "title": "SSE App Panel",
            "description": "App-only legacy SSE tool.",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "fail",
            "description": "Return an MCP tool error over legacy SSE.",
            "inputSchema": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    ]


def _handle_legacy_sse_tool_call(
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Dispatch `tools/call` for the in-process legacy SSE test app."""
    name = params.get("name")
    raw_args = params.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    if name == "ping":
        target = str(args.get("target", ""))
        return (
            {
                "structuredContent": {"source": "sse", "pong": target},
                "content": [{"type": "text", "text": f"pong:{target}"}],
            },
            None,
        )
    if name == "app_panel":
        return ({"content": [{"type": "text", "text": "sse-app-only"}]}, None)
    if name == "fail":
        reason = str(args.get("reason", ""))
        return (
            {
                "isError": True,
                "content": [{"type": "text", "text": f"sse-boom: {reason}"}],
            },
            None,
        )
    return (None, {"code": -32601, "message": f"Unknown tool: {name}"})


def _handle_legacy_sse_rpc(
    state: _LegacySSEServerState,
    method: str,
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Dispatch a single JSON-RPC 2.0 request for the legacy SSE test app."""
    if method == "initialize":
        state.initialize_count += 1
        return (
            {
                "protocolVersion": str(params.get("protocolVersion", "2025-03-26")),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "legacy-sse-bridge", "version": "1.0.0"},
            },
            None,
        )
    if method == "tools/list":
        return ({"tools": _legacy_sse_tools_descriptor_list()}, None)
    if method == "tools/call":
        return _handle_legacy_sse_tool_call(params)
    return (None, {"code": -32601, "message": f"Method not found: {method}"})


def _build_legacy_sse_app(state: _LegacySSEServerState) -> Litestar:
    """Build an in-process Litestar ASGI app serving legacy `/sse` and `POST /messages`."""

    @get("/sse")
    async def sse_stream() -> Stream:
        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
        state.sessions["1"] = queue

        async def event_generator() -> AsyncIterator[bytes]:
            try:
                yield b"event: endpoint\ndata: /messages?session=1\n\n"
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    event_name, payload = item
                    yield f"event: {event_name}\ndata: {payload}\n\n".encode()
            finally:
                state.disconnected.set()

        return Stream(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @post("/messages")
    async def post_messages(request: Request[Any, Any, Any]) -> Response[bytes]:
        body = decode_json(await request.body())
        session_id = request.query_params.get("session", "1")
        queue = state.sessions.get(session_id)
        if "id" not in body:
            if body.get("method") == "notifications/initialized":
                state.initialized_notifications += 1
            return Response(content=b"", status_code=202)
        if queue is None:
            return Response(content=b"session not found", status_code=404, media_type="text/plain")
        method = str(body.get("method", ""))
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        result, error = _handle_legacy_sse_rpc(state, method, params)
        envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
        if error is not None:
            envelope["error"] = error
        else:
            envelope["result"] = result if result is not None else {}
        await queue.put(("message", encode_json(envelope).decode("utf-8")))
        return Response(content=b"", status_code=202)

    return Litestar(route_handlers=[sse_stream, post_messages])


def _build_multi_transport_group(
    tmp_path: Path,
) -> tuple[
    ClientGroup,
    StreamableHTTPTransport,
    LegacySSEClientTransport,
    StdioClientTransport,
    _LegacySSEServerState,
]:
    """Create a live `ClientGroup` spanning Streamable HTTP, legacy SSE, and stdio subprocess."""
    http_server = _build_http_mcp_server()
    sse_state = _LegacySSEServerState()
    sse_app = _build_legacy_sse_app(sse_state)
    stdio_script = _write_stdio_stub(tmp_path)

    http_transport = StreamableHTTPTransport(
        "https://http.mcp.test/mcp",
        transport=ASGIStreamingTransport(http_server.app),
    )
    sse_transport = LegacySSEClientTransport(
        "https://sse.mcp.test/sse",
        transport=ASGIStreamingTransport(sse_app),
    )
    stdio_transport = StdioClientTransport(
        sys.executable,
        ("-u", str(stdio_script)),
        policy=StdioServerCommandPolicy(allowed_commands=(sys.executable,)),
    )
    group = ClientGroup(
        {
            "http": http_transport,
            "sse": sse_transport,
            "stdio": stdio_transport,
        }
    )
    return group, http_transport, sse_transport, stdio_transport, sse_state


def _assert_namespaced_tool_descriptors(tools_by_name: dict[str, Any]) -> None:
    """Assert schemas, titles, icons, annotations, output schemas, and `_meta` on namespaced tools."""
    http_echo = tools_by_name["http_echo"]
    assert "message" in http_echo.parameters["properties"]
    assert http_echo.title == "HTTP Echo"
    assert http_echo.icons == [{"src": "https://example.com/http.svg"}]
    assert http_echo.annotations["readOnlyHint"] is True
    assert http_echo.output_schema is not None
    assert http_echo.meta == {"ui": {"visibility": ["model", "app"]}}

    sse_ping = tools_by_name["sse_ping"]
    assert "target" in sse_ping.parameters["properties"]
    assert sse_ping.title == "SSE Ping"
    assert sse_ping.icons == [{"src": "https://example.com/sse.svg"}]
    assert sse_ping.annotations["readOnlyHint"] is True
    assert sse_ping.output_schema is not None
    assert sse_ping.meta == {"ui": {"visibility": ["model", "app"]}}

    stdio_add = tools_by_name["stdio_add"]
    assert {"left", "right"} <= set(stdio_add.parameters["properties"])
    assert stdio_add.title == "Stdio Add"
    assert stdio_add.icons == [{"src": "https://example.com/stdio.svg"}]
    assert stdio_add.annotations["readOnlyHint"] is True
    assert stdio_add.output_schema is not None
    assert stdio_add.meta == {"ui": {"visibility": ["model", "app"]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("include_app_only", [False, True])
async def test_discover_mcp_tools_client_group_multi_transport_schemas_and_visibility(
    tmp_path: Path,
    include_app_only: bool,
) -> None:
    """`discover_mcp_tools` and `mcp_to_tools` expose namespaced schemas across HTTP, SSE, and stdio."""
    group, http_transport, sse_transport, stdio_transport, sse_state = _build_multi_transport_group(tmp_path)
    assert isinstance(group, MCPClientTransport)

    async with group:
        discovered = await discover_mcp_tools(group, initialize=True, include_app_only=include_app_only)
        tools_by_name = {tool.name: tool for tool in discovered}

        assert group.server_info["http"]["name"] == "http-bridge-server"
        assert group.server_info["sse"]["name"] == "legacy-sse-bridge"
        assert group.server_info["stdio"]["name"] == "stdio-bridge-stub"
        assert sse_state.initialize_count == 1
        assert sse_state.initialized_notifications == 1

        assert http_transport._owned_http_client is not None
        assert http_transport._owned_http_client.is_closed is False
        assert sse_transport._owned_http_client is not None
        assert sse_transport._owned_http_client.is_closed is False
        assert stdio_transport._process is not None
        assert stdio_transport._process.returncode is None

        expected_visible = {
            "http_echo",
            "http_fail",
            "sse_ping",
            "sse_fail",
            "stdio_add",
            "stdio_fail",
            "stdio_state",
        }
        expected_app_only = {"http_app_panel", "sse_app_panel", "stdio_app_panel"}
        expected_names = expected_visible | expected_app_only if include_app_only else expected_visible
        assert set(tools_by_name) == expected_names

        _assert_namespaced_tool_descriptors(tools_by_name)

        assert await tools_by_name["http_echo"].execute({"message": "bridge"}) == {
            "source": "http",
            "message": "bridge",
        }
        assert await tools_by_name["sse_ping"].execute({"target": "node-1"}) == {"source": "sse", "pong": "node-1"}
        assert await tools_by_name["stdio_add"].execute({"left": 11, "right": 31}) == {"source": "stdio", "sum": 42}
        assert await tools_by_name["stdio_state"].execute({}) == {"initialized": True}

        cached_tools = {tool.name: tool for tool in mcp_to_tools(group, include_app_only=include_app_only)}
        assert set(cached_tools) == expected_names
        assert await cached_tools["stdio_add"].execute({"left": 2, "right": 3}) == {"source": "stdio", "sum": 5}
        if include_app_only:
            assert await cached_tools["http_app_panel"].execute({}) == "http-app-only"
            assert await cached_tools["sse_app_panel"].execute({}) == "sse-app-only"
            assert await cached_tools["stdio_app_panel"].execute({}) == "stdio-app-only"

    await asyncio.wait_for(sse_state.disconnected.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_agent_runtime_executes_multi_transport_client_group_end_to_end(tmp_path: Path) -> None:
    """`AgentRuntime` + `MockModelClient` executes live tool calls across HTTP, SSE, and stdio in `ClientGroup`."""
    group, _, _, _, sse_state = _build_multi_transport_group(tmp_path)

    async with group:
        tools = await discover_mcp_tools(group, initialize=True)
        model = MockModelClient(
            responses=[
                [
                    ModelDelta(
                        event_type="tool_call",
                        tool_name="http_echo",
                        call_id="call-http-1",
                        arguments={"message": "from-agent"},
                    ),
                    ModelDelta(
                        event_type="tool_call",
                        tool_name="sse_ping",
                        call_id="call-sse-2",
                        arguments={"target": "edge-gw"},
                    ),
                    ModelDelta(
                        event_type="tool_call",
                        tool_name="stdio_add",
                        call_id="call-stdio-3",
                        arguments={"left": 19, "right": 23},
                    ),
                ],
                [
                    ModelDelta(
                        event_type="delta",
                        text="All three transports succeeded.",
                    ),
                ],
            ]
        )
        agent = Agent(
            name="multi_transport_agent",
            instructions="Invoke tools across all configured MCP servers.",
            tools=tools,
            model=model,
        )
        runtime = AgentRuntime(target=agent)

        response = await runtime.run_turn(TurnRequest(user_message="Run echo, ping, and add."))

        assert response.output == "All three transports succeeded."
        assert len(model.call_history) == 2

        second_turn_messages = model.call_history[1]["messages"]
        tool_messages = [message for message in second_turn_messages if message.role == "tool"]
        assert len(tool_messages) == 1
        results_by_id = {res.call_id: res for res in tool_messages[0].tool_results}
        assert set(results_by_id) == {"call-http-1", "call-sse-2", "call-stdio-3"}

        assert results_by_id["call-http-1"].is_error is False
        assert results_by_id["call-http-1"].content == {"source": "http", "message": "from-agent"}

        assert results_by_id["call-sse-2"].is_error is False
        assert results_by_id["call-sse-2"].content == {"source": "sse", "pong": "edge-gw"}

        assert results_by_id["call-stdio-3"].is_error is False
        assert results_by_id["call-stdio-3"].content == {"source": "stdio", "sum": 42}

    await asyncio.wait_for(sse_state.disconnected.wait(), timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "expected_fragment"),
    [
        ("http_fail", "http-boom: bad-input"),
        ("sse_fail", "sse-boom: bad-input"),
        ("stdio_fail", "stdio-boom: bad-input"),
    ],
)
async def test_client_group_tool_errors_propagate_through_tool_execute_and_agent_runtime(
    tmp_path: Path,
    tool_name: str,
    expected_fragment: str,
) -> None:
    """`MCPClientError` propagates cleanly through `Tool.execute` and into `AgentRuntime` error results."""
    group, _, _, _, sse_state = _build_multi_transport_group(tmp_path)

    async with group:
        tools = await discover_mcp_tools(group, initialize=True)
        tools_by_name = {tool.name: tool for tool in tools}

        with pytest.raises(MCPClientError, match=expected_fragment) as exc_info:
            await tools_by_name[tool_name].execute({"reason": "bad-input"})
        assert isinstance(exc_info.value.data, dict)
        assert exc_info.value.data.get("isError") is True

        model = MockModelClient(
            responses=[
                [
                    ModelDelta(
                        event_type="tool_call",
                        tool_name=tool_name,
                        call_id="call-fail-1",
                        arguments={"reason": "bad-input"},
                    ),
                ],
                [
                    ModelDelta(event_type="delta", text="Handled remote tool failure."),
                ],
            ]
        )
        agent = Agent(name="error_agent", tools=tools, model=model)
        runtime = AgentRuntime(target=agent)
        response = await runtime.run_turn(TurnRequest(user_message="Invoke failing tool."))

        assert response.output == "Handled remote tool failure."
        assert len(model.call_history) == 2
        tool_messages = [message for message in model.call_history[1]["messages"] if message.role == "tool"]
        assert len(tool_messages) == 1
        failed_result = tool_messages[0].tool_results[0]
        assert failed_result.call_id == "call-fail-1"
        assert failed_result.name == tool_name
        assert failed_result.is_error is True
        assert isinstance(failed_result.content, dict)
        assert "MCPClientError" in str(failed_result.content.get("error", ""))

    await asyncio.wait_for(sse_state.disconnected.wait(), timeout=2.0)


def _build_single_transport_case(
    tmp_path: Path,
    transport_kind: str,
) -> tuple[MCPClientTransport, _LegacySSEServerState | None, str, dict[str, Any], dict[str, Any], str, str]:
    """Construct one single-transport instance and its expected tool/error metadata."""
    if transport_kind == "streamable_http":
        http_server = _build_http_mcp_server()
        transport: MCPClientTransport = StreamableHTTPTransport(
            "https://http.mcp.test/mcp",
            transport=ASGIStreamingTransport(http_server.app),
        )
        return (
            transport,
            None,
            "echo",
            {"message": "solo-http"},
            {"source": "http", "message": "solo-http"},
            "http-bridge-server",
            "http-boom: solo-err",
        )
    if transport_kind == "legacy_sse":
        sse_state = _LegacySSEServerState()
        sse_app = _build_legacy_sse_app(sse_state)
        return (
            LegacySSEClientTransport(
                "https://sse.mcp.test/sse",
                transport=ASGIStreamingTransport(sse_app),
            ),
            sse_state,
            "ping",
            {"target": "solo-sse"},
            {"source": "sse", "pong": "solo-sse"},
            "legacy-sse-bridge",
            "sse-boom: solo-err",
        )
    stdio_script = _write_stdio_stub(tmp_path)
    return (
        StdioClientTransport(
            sys.executable,
            ("-u", str(stdio_script)),
            policy=StdioServerCommandPolicy(allowed_commands=(sys.executable,)),
        ),
        None,
        "add",
        {"left": 4, "right": 6},
        {"source": "stdio", "sum": 10},
        "stdio-bridge-stub",
        "stdio-boom: solo-err",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_kind", ["streamable_http", "legacy_sse", "stdio"])
@pytest.mark.parametrize("include_app_only", [False, True])
@pytest.mark.parametrize("initialize", [False, True])
async def test_discover_mcp_tools_single_transports_visibility_initialize_and_non_closure(
    tmp_path: Path,
    transport_kind: str,
    include_app_only: bool,
    initialize: bool,
) -> None:
    """Single `MCPClientTransport` instances work directly with `discover_mcp_tools` and remain caller-owned."""
    (
        transport,
        sse_state,
        primary_tool,
        primary_args,
        expected_result,
        expected_server_name,
        expected_err_prefix,
    ) = _build_single_transport_case(tmp_path, transport_kind)
    assert isinstance(transport, MCPClientTransport)

    async with transport:
        tools = await discover_mcp_tools(
            transport,
            initialize=initialize,
            include_app_only=include_app_only,
        )
        tools_by_name = {tool.name: tool for tool in tools}

        if initialize:
            assert transport.server_info.get("name") == expected_server_name
        else:
            assert transport.server_info == {}

        assert primary_tool in tools_by_name
        if include_app_only:
            assert "app_panel" in tools_by_name
        else:
            assert "app_panel" not in tools_by_name

        assert await tools_by_name[primary_tool].execute(primary_args) == expected_result

        with pytest.raises(MCPClientError, match=expected_err_prefix) as err_info:
            await tools_by_name["fail"].execute({"reason": "solo-err"})
        assert isinstance(err_info.value.data, dict)
        assert err_info.value.data.get("isError") is True

        cached_names = {tool.name for tool in mcp_to_tools(transport, include_app_only=include_app_only)}
        assert cached_names == set(tools_by_name)
        assert await transport.list_tools()

    if sse_state is not None:
        await asyncio.wait_for(sse_state.disconnected.wait(), timeout=2.0)


def _make_recording_asgi_transport(
    app: Any,
    observed_rpc_methods: list[str],
) -> httpx2.AsyncBaseTransport:
    """Wrap `ASGIStreamingTransport(app)` to record every JSON-RPC method sent in request bodies."""
    inner_transport = ASGIStreamingTransport(app)

    class _RecordingTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            if request.content:
                payload = decode_json(request.content)
                if isinstance(payload, dict) and isinstance(payload.get("method"), str):
                    observed_rpc_methods.append(payload["method"])
            return await inner_transport.handle_async_request(request)

    return _RecordingTransport()


async def _assert_discovered_http_echo(tools: list[Any], *, message: str) -> None:
    """Assert `echo` is discovered, `app_panel` is filtered, and executing `echo` returns live data."""
    by_name = {tool.name: tool for tool in tools}
    assert "echo" in by_name
    assert "app_panel" not in by_name
    assert await by_name["echo"].execute({"message": message}) == {
        "source": "http",
        "message": message,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("client_mode", ["mcp_client", "httpx_client", "url_string"])
@pytest.mark.parametrize("initialize", [False, True])
async def test_discover_mcp_tools_preserves_http_client_httpx_and_url_string_modes(
    monkeypatch: pytest.MonkeyPatch,
    client_mode: str,
    initialize: bool,
) -> None:
    """`discover_mcp_tools` preserves existing `MCPStreamableHTTPClient`, `httpx2.AsyncClient`, and URL string paths."""
    http_server = _build_http_mcp_server()
    observed_rpc_methods: list[str] = []
    recording_transport = _make_recording_asgi_transport(http_server.app, observed_rpc_methods)

    if client_mode == "mcp_client":
        mcp_client = MCPStreamableHTTPClient(
            endpoint="https://http.mcp.test/mcp",
            transport=recording_transport,
        )
        async with mcp_client:
            tools = await discover_mcp_tools(mcp_client, initialize=initialize)
            assert ("server/discover" in observed_rpc_methods) is initialize
            if initialize:
                assert mcp_client.server_info.get("name") == "http-bridge-server"
            else:
                assert mcp_client.server_info == {}
            await _assert_discovered_http_echo(tools, message="legacy-client")
            assert mcp_client._client is not None
            assert mcp_client._client.is_closed is False
        return

    if client_mode == "httpx_client":
        http_client = httpx2.AsyncClient(
            base_url="https://http.mcp.test",
            transport=recording_transport,
        )
        try:
            tools = await discover_mcp_tools(http_client, url="/mcp", initialize=initialize)
            assert http_client.is_closed is False
            assert ("server/discover" in observed_rpc_methods) is initialize
            await _assert_discovered_http_echo(tools, message="httpx-direct")
            assert http_client.is_closed is False
        finally:
            await http_client.aclose()
        return

    created_clients: list[httpx2.AsyncClient] = []

    class _ASGIAsyncClient(httpx2.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = recording_transport
            super().__init__(*args, **kwargs)
            created_clients.append(self)

    monkeypatch.setattr(httpx2, "AsyncClient", _ASGIAsyncClient)
    try:
        tools = await discover_mcp_tools("https://http.mcp.test/mcp", initialize=initialize)
        assert len(created_clients) == 1
        assert created_clients[0].is_closed is True
        assert ("server/discover" in observed_rpc_methods) is initialize
        await _assert_discovered_http_echo(tools, message="url-str")
        assert len(created_clients) == 2
        assert created_clients[1].is_closed is True
    finally:
        await asyncio.gather(*(created.aclose() for created in created_clients if not created.is_closed))


@pytest.mark.asyncio
async def test_discover_mcp_tools_url_string_closes_client_on_discovery_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`discover_mcp_tools(url_str)` closes its transient `httpx2.AsyncClient` even when discovery fails."""
    created_clients: list[httpx2.AsyncClient] = []

    def _failing_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "application/json"},
            content=encode_json({"jsonrpc": "2.0", "id": "1", "error": {"code": -32000, "message": "boom"}}),
        )

    class _FailingAsyncClient(httpx2.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx2.MockTransport(_failing_handler)
            super().__init__(*args, **kwargs)
            created_clients.append(self)

    monkeypatch.setattr(httpx2, "AsyncClient", _FailingAsyncClient)
    with pytest.raises(MCPClientError):
        await discover_mcp_tools("https://http.mcp.test/mcp", initialize=True)

    assert len(created_clients) == 1
    assert created_clients[0].is_closed is True

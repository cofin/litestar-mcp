"""Unit and in-process ASGI tests for `LegacySSEClientTransport`."""

import asyncio
import logging
import socket
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from litestar import Litestar, Request, Response, get, post
from litestar.response import Stream

from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.providers import RemoteMCPClient
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport, MCPClientTransport
from litestar_mcp.mcp.transports.legacy_sse import LegacySSEClientTransport


class _LegacySSEServerState:
    """Mutable session state shared between `GET /sse` and `POST /messages` handlers in test fixtures."""

    def __init__(
        self,
        *,
        announced_endpoint: str | None = "/messages?session=1",
        inline_200: bool = False,
        post_ack_status: int = 202,
        post_ack_body: bytes = b"",
        post_ack_media_type: str = "text/plain",
        notify_status: int = 202,
        drop_after_first_request: bool = False,
        hang_requests: bool = False,
        close_before_endpoint: bool = False,
        emit_notification_on_tool: str | None = None,
        delay_by_tool: dict[str, float] | None = None,
    ) -> None:
        self.announced_endpoint = announced_endpoint
        self.inline_200 = inline_200
        self.post_ack_status = post_ack_status
        self.post_ack_body = post_ack_body
        self.post_ack_media_type = post_ack_media_type
        self.notify_status = notify_status
        self.drop_after_first_request = drop_after_first_request
        self.hang_requests = hang_requests
        self.close_before_endpoint = close_before_endpoint
        self.emit_notification_on_tool = emit_notification_on_tool
        self.delay_by_tool = dict(delay_by_tool or {})
        self.sessions: dict[str, asyncio.Queue[tuple[str, str] | None]] = {}
        self.background_tasks: set[asyncio.Task[None]] = set()
        self.post_count = 0
        self.seen_notifications: list[dict[str, Any]] = []
        self.sse_disconnected = asyncio.Event()
        self.active_streams = 0


def _handle_tool_call(
    params: dict[str, Any],
    request: Request[Any, Any, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Dispatch `tools/call` for the in-process legacy SSE test fixture."""
    name = params.get("name")
    raw_args = params.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    if name == "sum_numbers":
        total = int(args["left"]) + int(args["right"])
        return (
            {
                "structuredContent": {"sum": total},
                "content": [{"type": "text", "text": str(total)}],
            },
            None,
        )
    if name == "greet":
        return ({"content": [{"type": "text", "text": f"hello {args['name']}"}]}, None)
    if name == "explode":
        return (
            {
                "isError": True,
                "content": [{"type": "text", "text": f"tool failed: {args['reason']}"}],
            },
            None,
        )
    if name == "echo_header":
        return (
            {
                "structuredContent": {
                    "x_custom": request.headers.get("x-custom"),
                    "authorization": request.headers.get("authorization"),
                }
            },
            None,
        )
    return (None, {"code": -32601, "message": f"Unknown tool: {name}"})


def _handle_tools_list(params: dict[str, Any]) -> dict[str, Any]:
    """Return paginated `tools/list` pages for the legacy SSE test fixture."""
    if params.get("cursor") is None:
        return {
            "tools": [
                {"name": "sum_numbers", "description": "Add two integers", "inputSchema": {"type": "object"}},
                {"name": "greet", "description": "Return greeting", "inputSchema": {"type": "object"}},
            ],
            "nextCursor": "page-2",
        }
    return {
        "tools": [
            {"name": "explode", "description": "Return isError", "inputSchema": {"type": "object"}},
            {"name": "echo_header", "description": "Echo headers", "inputSchema": {"type": "object"}},
        ],
    }


def _handle_resources_and_prompts(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """Dispatch resource, template, and prompt methods for the legacy SSE test fixture."""
    if method == "resources/list":
        return {"resources": [{"uri": "demo://status", "name": "status", "mimeType": "application/json"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": [{"uriTemplate": "demo://items/{item_id}", "name": "item_detail"}]}
    if method == "resources/read":
        uri = str(params.get("uri", ""))
        mime = "application/json" if uri == "demo://status" else "text/plain"
        text = '{"healthy":true}' if uri == "demo://status" else f"read:{uri}"
        return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}
    if method == "prompts/list":
        return {"prompts": [{"name": "summarize"}, {"name": "welcome"}]}
    if method == "prompts/get":
        prompt_name = str(params.get("name", ""))
        raw_prompt_args = params.get("arguments")
        prompt_args: dict[str, Any] = raw_prompt_args if isinstance(raw_prompt_args, dict) else {}
        text = f"Summarize {prompt_args.get('topic', '')}" if prompt_name == "summarize" else "Welcome aboard"
        return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    return None


def _handle_jsonrpc_call(
    method: str,
    params: dict[str, Any],
    request: Request[Any, Any, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Produce `(result, error)` for a test legacy MCP JSON-RPC request."""
    if method == "initialize":
        return (
            {
                "protocolVersion": str(params.get("protocolVersion", "2025-03-26")),
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "legacy-sse-demo", "version": "1.0.0"},
            },
            None,
        )
    if method == "tools/list":
        return (_handle_tools_list(params), None)
    if method == "tools/call":
        return _handle_tool_call(params, request)
    other = _handle_resources_and_prompts(method, params)
    if other is not None:
        return (other, None)
    return (None, {"code": -32601, "message": f"Method not found: {method}"})


async def _enqueue_sse_reply(
    state: _LegacySSEServerState,
    queue: asyncio.Queue[tuple[str, str] | None],
    envelope: dict[str, Any],
    *,
    tool_name: str | None,
) -> None:
    """Optionally delay, emit a server notification, and push the JSON-RPC response frame onto SSE."""
    delay = state.delay_by_tool.get(tool_name, 0.0) if tool_name is not None else 0.0
    if delay > 0:
        await asyncio.sleep(delay)
    if state.emit_notification_on_tool is not None and tool_name == state.emit_notification_on_tool:
        notification = {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
            "params": {"source": tool_name},
        }
        await queue.put(("message", encode_json(notification).decode("utf-8")))
    await queue.put(("message", encode_json(envelope).decode("utf-8")))


async def _dispatch_post_request(
    state: _LegacySSEServerState,
    request: Request[Any, Any, Any],
) -> Response[bytes]:
    """Handle one `POST /messages` JSON-RPC request against `state`."""
    state.post_count += 1
    body = decode_json(await request.body())
    session_id = request.query_params.get("session", "1")
    queue = state.sessions.get(session_id)

    if "id" not in body:
        state.seen_notifications.append(body)
        return Response(content=b"", status_code=state.notify_status)

    method = str(body.get("method", ""))
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    if state.drop_after_first_request and queue is not None:
        await queue.put(None)
        return Response(content=b"", status_code=202)
    if state.hang_requests:
        return Response(content=b"", status_code=202)

    result, error = _handle_jsonrpc_call(method, params, request)
    envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
    if error is not None:
        envelope["error"] = error
    else:
        envelope["result"] = result if result is not None else {}

    if state.inline_200:
        return Response(content=encode_json(envelope), status_code=200, media_type="application/json")
    if queue is None:
        return Response(content=b"session not found", status_code=404, media_type="text/plain")

    raw_tool = params.get("name") if method == "tools/call" else None
    tool_name = str(raw_tool) if raw_tool is not None else None
    delay = state.delay_by_tool.get(tool_name, 0.0) if tool_name is not None else 0.0
    if delay > 0:
        task = asyncio.create_task(_enqueue_sse_reply(state, queue, envelope, tool_name=tool_name))
        state.background_tasks.add(task)
        task.add_done_callback(state.background_tasks.discard)
    else:
        await _enqueue_sse_reply(state, queue, envelope, tool_name=tool_name)
    return Response(
        content=state.post_ack_body,
        status_code=state.post_ack_status,
        media_type=state.post_ack_media_type,
    )


def _build_legacy_sse_app(state: _LegacySSEServerState) -> Litestar:
    """Build an in-process Litestar ASGI app implementing a two-endpoint legacy MCP SSE server."""

    @get("/sse")
    async def sse_stream() -> Stream:
        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
        state.sessions["1"] = queue
        state.active_streams += 1

        async def event_generator() -> AsyncIterator[bytes]:
            try:
                if state.close_before_endpoint:
                    return
                if state.announced_endpoint is not None:
                    yield f"event: endpoint\ndata: {state.announced_endpoint}\n\n".encode()
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    event_name, payload = item
                    yield f"event: {event_name}\ndata: {payload}\n\n".encode()
            finally:
                state.active_streams -= 1
                state.sse_disconnected.set()

        return Stream(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @post("/messages")
    async def post_messages(request: Request[Any, Any, Any]) -> Response[bytes]:
        return await _dispatch_post_request(state, request)

    return Litestar(route_handlers=[sse_stream, post_messages])


class _TrackingAuth(httpx2.Auth):
    """Minimal `httpx2.Auth` implementation tracking close calls and injecting an Authorization header."""

    def __init__(self, header_value: str) -> None:
        self._header_value = header_value
        self.closed = False

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = self._header_value
        yield request

    async def close(self) -> None:
        self.closed = True


async def _assert_tools_surface(
    transport: LegacySSEClientTransport,
    received_notifications: list[dict[str, Any]],
) -> None:
    """Verify tool pagination, `.tools` cache, structured/text calls, headers, notifications, and `isError`."""
    tools = await transport.list_tools()
    assert [tool["name"] for tool in tools] == ["sum_numbers", "greet", "explode", "echo_header"]
    assert transport.tools == tools

    assert await transport.call_tool("sum_numbers", {"left": 8, "right": 13}) == {"sum": 21}
    assert await transport.call_tool("greet", {"name": "Legacy"}) == "hello Legacy"
    assert received_notifications == [
        {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
            "params": {"source": "greet"},
        }
    ]

    echoed = await transport.call_tool("echo_header")
    assert echoed["x_custom"] == "legacy-header"

    with pytest.raises(MCPClientError, match="tool failed: bad args") as exc_info:
        await transport.call_tool("explode", {"reason": "bad args"})
    assert isinstance(exc_info.value.data, dict)
    assert exc_info.value.data.get("isError") is True


async def _assert_resources_prompts_and_errors(transport: LegacySSEClientTransport) -> None:
    """Verify resource, template, prompt listing/rendering, and JSON-RPC error propagation."""
    resources = await transport.list_resources()
    assert resources == [{"uri": "demo://status", "name": "status", "mimeType": "application/json"}]

    templates = await transport.list_resource_templates()
    assert templates == [{"uriTemplate": "demo://items/{item_id}", "name": "item_detail"}]

    status_doc = await transport.read_resource("demo://status")
    assert status_doc["contents"][0]["text"] == '{"healthy":true}'

    prompts = await transport.list_prompts()
    assert [prompt["name"] for prompt in prompts] == ["summarize", "welcome"]

    prompt_rendered = await transport.get_prompt("summarize", {"topic": "SSE"})
    assert prompt_rendered["messages"][0]["content"]["text"] == "Summarize SSE"

    prompt_default = await transport.get_prompt("welcome")
    assert prompt_default["messages"][0]["content"]["text"] == "Welcome aboard"

    with pytest.raises(MCPClientError, match="Method not found") as rpc_exc:
        await transport.request("nonexistent/method", {})
    assert rpc_exc.value.code == -32601


def test_legacy_sse_transport_satisfies_protocols() -> None:
    """`LegacySSEClientTransport` satisfies `MCPClientTransport`, `RemoteMCPClient`, and `BaseMCPClientTransport`."""
    transport = LegacySSEClientTransport("https://mcp.test/sse")
    assert isinstance(transport, MCPClientTransport)
    assert isinstance(transport, RemoteMCPClient)
    assert isinstance(transport, BaseMCPClientTransport)
    assert transport.sse_url == "https://mcp.test/sse"
    assert transport.post_endpoint is None
    assert transport.protocol_version == "2025-03-26"
    assert transport.tools == []
    assert transport.server_capabilities == {}
    assert transport.server_info == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async_handler", [False, True])
async def test_legacy_sse_full_surface_and_notifications_over_asgi(is_async_handler: bool) -> None:
    """Live Litestar legacy SSE app exercises handshake, all MCP primitives, pagination, and notifications."""
    state = _LegacySSEServerState(emit_notification_on_tool="greet")
    app = _build_legacy_sse_app(state)
    received_notifications: list[dict[str, Any]] = []

    def _sync_handler(payload: dict[str, Any]) -> None:
        received_notifications.append(payload)

    async def _async_handler(payload: dict[str, Any]) -> None:
        received_notifications.append(payload)

    handler: Callable[[dict[str, Any]], Any] = _async_handler if is_async_handler else _sync_handler
    policy = OutboundURLPolicy(allowed_hosts=("mcp.test",))
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        headers={"X-Custom": "legacy-header"},
        url_policy=policy,
        notification_handler=handler,
    )
    initially_unconnected = transport.post_endpoint is None
    assert initially_unconnected

    async with transport:
        owned_client = transport._owned_http_client
        assert owned_client is not None
        assert owned_client.follow_redirects is False
        connected_endpoint = transport.post_endpoint
        assert connected_endpoint == "https://mcp.test/messages?session=1"

        init_result = await transport.initialize()
        assert init_result["serverInfo"]["name"] == "legacy-sse-demo"
        assert transport.server_info == {"name": "legacy-sse-demo", "version": "1.0.0"}
        assert "tools" in transport.server_capabilities
        assert transport.protocol_version == "2025-03-26"
        assert any(msg.get("method") == "notifications/initialized" for msg in state.seen_notifications)

        await _assert_tools_surface(transport, received_notifications)
        await _assert_resources_prompts_and_errors(transport)

    assert owned_client.is_closed is True
    assert transport.post_endpoint is None
    assert transport._sse_task is None
    await asyncio.wait_for(state.sse_disconnected.wait(), timeout=2.0)
    await transport.close()


@pytest.mark.asyncio
async def test_legacy_sse_concurrent_out_of_order_requests_and_raising_notification_handler() -> None:
    """Concurrent requests correlate independently out of order and notification handler errors never kill SSE."""
    state = _LegacySSEServerState(
        emit_notification_on_tool="greet",
        delay_by_tool={"sum_numbers": 0.06, "greet": 0.01},
    )
    app = _build_legacy_sse_app(state)
    handler_calls = 0

    def _failing_notification_handler(_payload: dict[str, Any]) -> None:
        nonlocal handler_calls
        handler_calls += 1
        msg = "notification boom"
        raise RuntimeError(msg)

    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        notification_handler=_failing_notification_handler,
    ) as transport:
        slow_result, fast_result = await asyncio.gather(
            transport.call_tool("sum_numbers", {"left": 3, "right": 4}),
            transport.call_tool("greet", {"name": "Fast"}),
        )
        assert slow_result == {"sum": 7}
        assert fast_result == "hello Fast"
        assert handler_calls == 1
        assert await transport.call_tool("sum_numbers", {"left": 10, "right": 20}) == {"sum": 30}


@pytest.mark.asyncio
async def test_legacy_sse_lazy_open_and_explicit_close() -> None:
    """Calling an RPC without `async with` lazily opens the SSE stream and `close()` tears it down cleanly."""
    state = _LegacySSEServerState()
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    )
    try:
        greeting = await transport.call_tool("greet", {"name": "Lazy"})
        assert greeting == "hello Lazy"
        owned_client = transport._owned_http_client
        assert owned_client is not None
        was_open = not owned_client.is_closed
        assert was_open
    finally:
        await transport.close()

    assert owned_client.is_closed is True
    assert transport._sse_task is None
    await asyncio.wait_for(state.sse_disconnected.wait(), timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sse_url", "announced_endpoint", "url_policy", "allow_cross_origin"),
    [
        ("https://mcp.test/sse", "https://evil.example/post", None, False),
        ("https://mcp.test/sse", "http://169.254.169.254/latest", None, False),
        ("https://mcp.test/sse", "//evil.example/post", None, False),
        ("https://mcp.test/sse", "http://mcp.test/messages", None, False),
        ("https://mcp.test/sse", "https://mcp.test:8443/messages", None, False),
        ("https://mcp.test/sse", "https://user:pass@mcp.test/messages", None, False),
        ("https://mcp.test/sse", "https://user@mcp.test/messages", None, True),
        ("https://mcp.test/sse", "javascript:alert(1)", None, True),
        ("https://mcp.test/sse", "file:///etc/passwd", None, True),
        ("https://mcp.test/sse", "   ", None, False),
        ("https://mcp.test/sse", "https://mcp.test/messages#frag", None, False),
        ("https://mcp.test/sse", "https://mcp.test\\evil/messages", None, True),
        ("https://mcp.test/sse", "https://mcp.test:99999/messages", None, True),
        (
            "https://mcp.test/sse",
            "https://evil.example/post",
            OutboundURLPolicy(allowed_hosts=("mcp.test",)),
            True,
        ),
        (
            "https://mcp.test/sse",
            "http://169.254.169.254/latest",
            OutboundURLPolicy(allowed_hosts=("mcp.test", "169.254.169.254"), allow_insecure_http=True),
            True,
        ),
    ],
)
async def test_legacy_sse_rejects_unsafe_or_cross_origin_endpoint_before_posting(
    sse_url: str,
    announced_endpoint: str,
    url_policy: OutboundURLPolicy | None,
    allow_cross_origin: bool,
) -> None:
    """Cross-origin, userinfo, invalid-scheme, and SSRF `event: endpoint` frames fail immediately with `URLPolicyError`."""
    state = _LegacySSEServerState(announced_endpoint=announced_endpoint)
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        sse_url,
        transport=ASGIStreamingTransport(app),
        url_policy=url_policy,
        allow_cross_origin_endpoint=allow_cross_origin,
        endpoint_timeout=10.0,
    )

    started = time.monotonic()
    with pytest.raises(URLPolicyError):
        async with transport:
            pass
    elapsed = time.monotonic() - started

    assert elapsed < 3.0
    assert state.post_count == 0
    assert transport.post_endpoint is None
    assert transport._sse_task is None
    assert transport._owned_http_client is None


@pytest.mark.asyncio
async def test_legacy_sse_rejects_malicious_mid_stream_endpoint_reannouncement() -> None:
    """A malicious second `event: endpoint` frame aborts the SSE stream without overwriting `post_endpoint`."""
    state = _LegacySSEServerState()
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    ) as transport:
        assert transport.post_endpoint == "https://mcp.test/messages?session=1"
        await state.sessions["1"].put(("endpoint", "https://evil.example/hijack"))
        await asyncio.wait_for(state.sse_disconnected.wait(), timeout=2.0)
        assert transport.post_endpoint == "https://mcp.test/messages?session=1"
        with pytest.raises(URLPolicyError):
            await transport.request("tools/list")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sse_url", "announced_endpoint"),
    [
        ("https://mcp.test/sse", "https://mcp.test:443/messages?session=1"),
        ("http://mcp.test/sse", "http://mcp.test:80/messages?session=1"),
        ("https://mcp.test/sse", "https://MCP.TEST/messages?session=1"),
        ("https://mcp.test/sse", "messages?session=1"),
        ("http://[::1]:8080/sse", "http://[0:0:0:0:0:0:0:1]:8080/messages?session=1"),
    ],
)
async def test_legacy_sse_accepts_normalized_same_origin_endpoints(
    sse_url: str,
    announced_endpoint: str,
) -> None:
    """Default ports `80`/`443`, host casing, and relative paths match the normalized origin of `sse_url`."""
    state = _LegacySSEServerState(announced_endpoint=announced_endpoint)
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        sse_url,
        transport=ASGIStreamingTransport(app),
    ) as transport:
        assert await transport.call_tool("greet", {"name": "Origin"}) == "hello Origin"


@pytest.mark.asyncio
async def test_legacy_sse_allows_cross_origin_endpoint_when_explicitly_permitted_and_allowlisted() -> None:
    """`allow_cross_origin_endpoint=True` permits an allowlisted cross-origin `POST` endpoint."""
    posted_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: https://api.mcp.test/messages\n\n",
            )
        posted_urls.append(str(request.url))
        body = decode_json(request.content)
        return httpx2.Response(
            200,
            headers={"content-type": "application/json"},
            content=encode_json({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "ok"}]}}),
        )

    policy = OutboundURLPolicy(allowed_hosts=("sse.mcp.test", "api.mcp.test"))
    async with LegacySSEClientTransport(
        "https://sse.mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
        url_policy=policy,
        allow_cross_origin_endpoint=True,
    ) as transport:
        assert transport.post_endpoint == "https://api.mcp.test/messages"
        tools = await transport.list_tools()

    assert tools == [{"name": "ok"}]
    assert posted_urls == ["https://api.mcp.test/messages"]


@pytest.mark.asyncio
async def test_legacy_sse_inline_200_json_fallback_success_and_error() -> None:
    """Inline HTTP `200 OK` JSON-RPC responses resolve immediately without waiting for an SSE frame."""
    state = _LegacySSEServerState(inline_200=True)
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    ) as transport:
        init_res = await transport.initialize()
        assert init_res["serverInfo"]["name"] == "legacy-sse-demo"
        assert await transport.call_tool("sum_numbers", {"left": 2, "right": 3}) == {"sum": 5}
        with pytest.raises(MCPClientError, match="Method not found") as exc_info:
            await transport.request("unknown/inline")
        assert exc_info.value.code == -32601


@pytest.mark.asyncio
async def test_legacy_sse_200_plain_ack_still_resolves_via_sse_frame() -> None:
    """An HTTP `200 OK` non-JSON acknowledgement still resolves from the correlated SSE `event: message` frame."""
    state = _LegacySSEServerState(
        post_ack_status=200,
        post_ack_body=b"Accepted",
        post_ack_media_type="text/plain",
    )
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    ) as transport:
        assert await transport.call_tool("greet", {"name": "Ack"}) == "hello Ack"


@pytest.mark.asyncio
@pytest.mark.parametrize("notify_status", [200, 202, 204])
async def test_legacy_sse_notify_accepts_2xx_without_waiting_on_sse(notify_status: int) -> None:
    """`notify()` accepts `200`, `202`, and `204` responses without waiting on SSE."""
    state = _LegacySSEServerState(notify_status=notify_status)
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    ) as transport:
        await transport.notify("notifications/roots/list_changed", {"reason": "refresh"})

    assert state.seen_notifications == [
        {
            "jsonrpc": "2.0",
            "method": "notifications/roots/list_changed",
            "params": {"reason": "refresh"},
        }
    ]


@pytest.mark.asyncio
async def test_legacy_sse_missing_endpoint_times_out_after_endpoint_timeout() -> None:
    """An SSE stream that never announces `event: endpoint` fails after `endpoint_timeout` and cleans up."""
    state = _LegacySSEServerState(announced_endpoint=None)
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        endpoint_timeout=0.08,
    )

    with pytest.raises(MCPClientError, match="Timed out"):
        async with transport:
            pass

    assert transport.post_endpoint is None
    assert transport._sse_task is None
    assert transport._owned_http_client is None
    await asyncio.wait_for(state.sse_disconnected.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_legacy_sse_premature_close_before_endpoint_fails_immediately() -> None:
    """Premature SSE EOF before `event: endpoint` wakes `__aenter__` immediately instead of waiting for timeout."""
    state = _LegacySSEServerState(close_before_endpoint=True)
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        endpoint_timeout=10.0,
    )

    started = time.monotonic()
    with pytest.raises(MCPClientError, match="closed before announcing"):
        async with transport:
            pass
    assert time.monotonic() - started < 3.0
    assert transport._sse_task is None


@pytest.mark.asyncio
async def test_legacy_sse_mid_stream_disconnect_fails_pending_request_promptly() -> None:
    """Closing the SSE stream while a `202` request is pending fails the request immediately with `MCPClientError`."""
    state = _LegacySSEServerState(drop_after_first_request=True)
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        request_timeout=10.0,
    ) as transport:
        started = time.monotonic()
        with pytest.raises(MCPClientError, match="closed"):
            await transport.request("tools/list")
        assert time.monotonic() - started < 3.0


@pytest.mark.asyncio
async def test_legacy_sse_request_timeout_fails_and_clears_pending_entry() -> None:
    """A `202` request that receives no matching SSE reply fails after `request_timeout` and clears `_pending`."""
    state = _LegacySSEServerState(hang_requests=True)
    app = _build_legacy_sse_app(state)
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        request_timeout=0.08,
    ) as transport:
        with pytest.raises(MCPClientError, match="Timed out"):
            await transport.request("tools/list")
        assert transport._pending == {}


@pytest.mark.asyncio
async def test_legacy_sse_close_fails_inflight_pending_request() -> None:
    """Explicitly calling `close()` fails any in-flight `202` request with `MCPClientError`."""
    state = _LegacySSEServerState(hang_requests=True)
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        request_timeout=10.0,
    )
    await transport.__aenter__()
    pending_task = asyncio.create_task(transport.request("tools/list"))
    await asyncio.sleep(0.03)
    await transport.close()

    with pytest.raises(MCPClientError, match="closed"):
        await pending_task


@pytest.mark.asyncio
async def test_legacy_sse_max_event_size_violation_fails_stream() -> None:
    """An SSE event exceeding `max_event_size` fails promptly with `MCPClientError`."""
    oversized_endpoint = "/messages?" + ("a" * 256)
    state = _LegacySSEServerState(announced_endpoint=oversized_endpoint)
    app = _build_legacy_sse_app(state)
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        max_event_size=64,
        endpoint_timeout=10.0,
    )

    started = time.monotonic()
    with pytest.raises(MCPClientError, match="byte limit"):
        async with transport:
            pass
    assert time.monotonic() - started < 3.0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["sse_get", "post_request", "post_notify"])
async def test_legacy_sse_refuses_http_redirects_without_following(stage: str) -> None:
    """HTTP `3xx` redirects on `GET /sse`, `POST` requests, or `POST` notifications are never followed."""
    seen_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(f"{request.method} {request.url}")
        if request.method == "GET":
            if stage == "sse_get":
                return httpx2.Response(302, headers={"location": "http://169.254.169.254/latest"})
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        return httpx2.Response(307, headers={"location": "https://evil.example/steal"})

    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
        endpoint_timeout=10.0,
    )

    if stage == "sse_get":
        started = time.monotonic()
        with pytest.raises(MCPClientError, match="redirect"):
            async with transport:
                pass
        assert time.monotonic() - started < 3.0
        assert seen_urls == ["GET https://mcp.test/sse"]
    else:
        async with transport:
            with pytest.raises(MCPClientError, match="redirect"):
                if stage == "post_request":
                    await transport.request("tools/list")
                else:
                    await transport.notify("notifications/initialized")
        assert seen_urls == ["GET https://mcp.test/sse", "POST https://mcp.test/messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["sse_get_500", "sse_get_401_json", "post_403_json", "post_502_plain", "notify_500"])
async def test_legacy_sse_http_error_statuses_raise_mcp_client_error(stage: str) -> None:
    """HTTP `>= 400` responses on `GET /sse` or `POST` fail immediately with `MCPClientError`."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            if stage == "sse_get_500":
                return httpx2.Response(500, text="server error")
            if stage == "sse_get_401_json":
                return httpx2.Response(
                    401,
                    headers={"content-type": "application/json"},
                    content=encode_json({"jsonrpc": "2.0", "error": {"code": -32001, "message": "auth required"}}),
                )
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        if stage == "post_403_json":
            return httpx2.Response(
                403,
                headers={"content-type": "application/json"},
                content=encode_json({"jsonrpc": "2.0", "error": {"code": -32003, "message": "forbidden"}}),
            )
        if stage == "post_502_plain":
            return httpx2.Response(502, text="bad gateway")
        return httpx2.Response(500, text="notify failed")

    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
        endpoint_timeout=10.0,
    )

    if stage == "sse_get_500":
        started = time.monotonic()
        with pytest.raises(MCPClientError, match="HTTP 500"):
            async with transport:
                pass
        assert time.monotonic() - started < 3.0
    elif stage == "sse_get_401_json":
        with pytest.raises(MCPClientError, match="auth required") as sse_exc:
            async with transport:
                pass
        assert sse_exc.value.code == -32001
    elif stage == "post_403_json":
        async with transport:
            with pytest.raises(MCPClientError, match="forbidden") as exc_info:
                await transport.request("tools/list")
            assert exc_info.value.code == -32003
    elif stage == "post_502_plain":
        async with transport:
            with pytest.raises(MCPClientError, match="HTTP 502"):
                await transport.request("tools/list")
    else:
        async with transport:
            with pytest.raises(MCPClientError, match="HTTP 500"):
                await transport.notify("notifications/initialized")


@pytest.mark.asyncio
async def test_legacy_sse_post_transport_error_wraps_into_mcp_client_error() -> None:
    """`httpx2.HTTPError` raised while posting a JSON-RPC message is surfaced as `MCPClientError`."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        msg = "connection reset"
        raise httpx2.ConnectError(msg, request=request)

    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
    ) as transport:
        with pytest.raises(MCPClientError, match="connection reset"):
            await transport.request("tools/list")


@pytest.mark.parametrize(
    ("sse_url", "policy"),
    [
        ("https://mcp.test/sse", OutboundURLPolicy()),
        ("https://evil.example/sse", OutboundURLPolicy(allowed_hosts=("mcp.test",))),
        ("http://mcp.test/sse", OutboundURLPolicy(allowed_hosts=("mcp.test",))),
        ("https://169.254.169.254/sse", OutboundURLPolicy(allowed_hosts=("169.254.169.254",))),
        ("https://user:pass@mcp.test/sse", OutboundURLPolicy(allowed_hosts=("mcp.test",))),
    ],
)
def test_legacy_sse_initial_url_policy_sync_rejection(sse_url: str, policy: OutboundURLPolicy) -> None:
    """`LegacySSEClientTransport.__init__` validates `sse_url` synchronously against `url_policy`."""
    with pytest.raises(URLPolicyError):
        LegacySSEClientTransport(sse_url, url_policy=policy)


@pytest.mark.asyncio
async def test_legacy_sse_dns_ssrf_rejection_on_sse_and_post_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live DNS resolution to a private IP raises `URLPolicyError` for both `sse_url` and `post_endpoint`."""

    def _fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    policy = OutboundURLPolicy(allowed_hosts=("rebind.example.test", "api.rebind.example.test"))
    transport = LegacySSEClientTransport(
        "https://rebind.example.test/sse",
        url_policy=policy,
        allow_cross_origin_endpoint=True,
    )

    try:
        with pytest.raises(URLPolicyError, match="disallowed IP"):
            async with transport:
                pass
        assert transport._owned_http_client is None
        assert transport._sse_task is None
        with pytest.raises(URLPolicyError, match="disallowed IP"):
            await transport._validate_post_endpoint("https://api.rebind.example.test/messages")
    finally:
        await transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async_provider", [False, True])
async def test_legacy_sse_token_provider_injects_bearer_and_retries_once_on_401(is_async_provider: bool) -> None:
    """`token_provider` injects Bearer credentials on SSE and POST and retries once after HTTP 401."""
    tokens = iter(
        [
            "test-token-placeholder-sse",
            "test-token-placeholder-expired",
            "test-token-placeholder-fresh",
        ]
    )
    seen_post_auth: list[str | None] = []

    def _sync_provider() -> str:
        return next(tokens)

    async def _async_provider() -> str:
        return next(tokens)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            assert request.headers.get("authorization") == "Bearer test-token-placeholder-sse"
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        auth_value = request.headers.get("authorization")
        seen_post_auth.append(auth_value)
        if auth_value == "Bearer test-token-placeholder-expired":
            return httpx2.Response(401, text="expired")
        body = decode_json(request.content)
        return httpx2.Response(
            200,
            headers={"content-type": "application/json"},
            content=encode_json({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "ok"}]}}),
        )

    provider: Any = _async_provider if is_async_provider else _sync_provider
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
        token_provider=provider,
    ) as transport:
        tools = await transport.list_tools()

    assert tools == [{"name": "ok"}]
    assert seen_post_auth == [
        "Bearer test-token-placeholder-expired",
        "Bearer test-token-placeholder-fresh",
    ]


@pytest.mark.asyncio
async def test_legacy_sse_does_not_close_caller_client_or_auth() -> None:
    """Caller-supplied `httpx2.AsyncClient` and `httpx2.Auth` instances stay open after `close()`."""
    state = _LegacySSEServerState()
    app = _build_legacy_sse_app(state)
    custom_auth = _TrackingAuth("Bearer test-token-placeholder")
    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        auth=custom_auth,
    ) as auth_transport:
        echoed = await auth_transport.call_tool("echo_header")
        assert echoed["authorization"] == "Bearer test-token-placeholder"
    assert custom_auth.closed is False

    custom_client = httpx2.AsyncClient(transport=ASGIStreamingTransport(app))
    try:
        async with LegacySSEClientTransport(
            "https://mcp.test/sse",
            client=custom_client,
            headers={"X-Custom": "custom-client"},
        ) as client_transport:
            echoed_custom = await client_transport.call_tool("echo_header")
            assert echoed_custom["x_custom"] == "custom-client"
        assert custom_client.is_closed is False
    finally:
        await custom_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "expected_exc"),
    [
        ("auth_and_token_provider", ValueError),
        ("client_and_auth", ValueError),
        ("client_and_token_provider", ValueError),
        ("client_and_transport", ValueError),
        ("endpoint_timeout_zero", ValueError),
        ("endpoint_timeout_negative", ValueError),
        ("endpoint_timeout_nan", ValueError),
        ("endpoint_timeout_inf", ValueError),
        ("endpoint_timeout_bool", ValueError),
        ("request_timeout_zero", ValueError),
        ("request_timeout_negative", ValueError),
        ("request_timeout_nan", ValueError),
        ("request_timeout_inf", ValueError),
        ("request_timeout_bool", ValueError),
        ("max_event_size_zero", ValueError),
        ("max_event_size_bool", ValueError),
        ("empty_protocol_version", ValueError),
        ("non_callable_token_provider", TypeError),
        ("non_callable_notification_handler", TypeError),
        ("bad_url_policy", TypeError),
    ],
)
async def test_legacy_sse_constructor_validation(case_name: str, expected_exc: type[Exception]) -> None:
    """Mutually exclusive or invalid constructor arguments fail fast with clear exceptions."""
    custom_client = httpx2.AsyncClient() if case_name.startswith("client_and_") else None
    cases: dict[str, dict[str, Any]] = {
        "auth_and_token_provider": {
            "auth": _TrackingAuth("Bearer test-token-placeholder"),
            "token_provider": lambda: "test-token-placeholder",
        },
        "client_and_auth": {
            "client": custom_client,
            "auth": _TrackingAuth("Bearer test-token-placeholder"),
        },
        "client_and_token_provider": {
            "client": custom_client,
            "token_provider": lambda: "test-token-placeholder",
        },
        "client_and_transport": {
            "client": custom_client,
            "transport": httpx2.MockTransport(lambda _req: httpx2.Response(200)),
        },
        "endpoint_timeout_zero": {"endpoint_timeout": 0.0},
        "endpoint_timeout_negative": {"endpoint_timeout": -1.0},
        "endpoint_timeout_nan": {"endpoint_timeout": float("nan")},
        "endpoint_timeout_inf": {"endpoint_timeout": float("inf")},
        "endpoint_timeout_bool": {"endpoint_timeout": True},
        "request_timeout_zero": {"request_timeout": 0.0},
        "request_timeout_negative": {"request_timeout": -2.0},
        "request_timeout_nan": {"request_timeout": float("nan")},
        "request_timeout_inf": {"request_timeout": float("inf")},
        "request_timeout_bool": {"request_timeout": False},
        "max_event_size_zero": {"max_event_size": 0},
        "max_event_size_bool": {"max_event_size": True},
        "empty_protocol_version": {"protocol_version": "   "},
        "non_callable_token_provider": {"token_provider": "not-callable"},
        "non_callable_notification_handler": {"notification_handler": "not-callable"},
        "bad_url_policy": {"url_policy": "not-a-policy"},
    }
    try:
        with pytest.raises(expected_exc):
            LegacySSEClientTransport("https://mcp.test/sse", **cases[case_name])
    finally:
        if custom_client is not None:
            await custom_client.aclose()


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://mcp.test/sse",
        "https://user:pass@mcp.test/sse",
        "https:///sse",
    ],
)
def test_legacy_sse_rejects_invalid_sse_url_without_policy(bad_url: str) -> None:
    """Invalid schemes, missing hosts, blank URLs, and userinfo on `sse_url` fail in `__init__`."""
    with pytest.raises(ValueError):
        LegacySSEClientTransport(bad_url)


@pytest.mark.asyncio
async def test_legacy_sse_async_notification_handler_reentrant_failing_and_closed() -> None:
    """Async notification handlers run as tracked tasks: re-entrant calls work, errors log, and `close()` cancels them."""
    state = _LegacySSEServerState(emit_notification_on_tool="greet")
    app = _build_legacy_sse_app(state)
    reentrant_tools: list[str] = []
    logged_records: list[logging.LogRecord] = []
    slow_cancelled = asyncio.Event()
    slow_started = asyncio.Event()
    call_count = 0

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged_records.append(record)

    async def _async_handler(_payload: dict[str, Any]) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tools = await transport.list_tools()
            reentrant_tools.extend(tool["name"] for tool in tools)
            return
        if call_count == 2:
            msg = "async notification boom"
            raise RuntimeError(msg)
        slow_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise

    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
        notification_handler=_async_handler,
    )
    sse_logger = logging.getLogger("litestar_mcp.mcp.transports.legacy_sse")
    log_handler = _ListHandler()
    sse_logger.addHandler(log_handler)
    try:
        async with transport:
            await transport.initialize()
            assert await transport.call_tool("greet", {"name": "Reentrant"}) == "hello Reentrant"
            await asyncio.sleep(0.05)
            assert reentrant_tools == ["sum_numbers", "greet", "explode", "echo_header"]

            assert await transport.call_tool("greet", {"name": "Failing"}) == "hello Failing"
            await asyncio.sleep(0.05)
            assert any(
                isinstance(record.exc_info, tuple) and "async notification boom" in str(record.exc_info[1])
                for record in logged_records
            )

            assert await transport.call_tool("greet", {"name": "Slow"}) == "hello Slow"
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
    finally:
        sse_logger.removeHandler(log_handler)

    await asyncio.wait_for(slow_cancelled.wait(), timeout=2.0)
    assert transport._notification_tasks == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sse_message", "inline_200"])
async def test_legacy_sse_error_null_treated_as_success(mode: str) -> None:
    """JSON-RPC responses with explicit `'error': None` resolve `result` instead of raising `MCPClientError`."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        body = decode_json(request.content)
        envelope = {"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}, "error": None}
        if mode == "inline_200":
            return httpx2.Response(
                200,
                headers={"content-type": "application/json"},
                content=encode_json(envelope),
            )
        return httpx2.Response(200)

    if mode == "sse_message":
        state = _LegacySSEServerState()
        app = _build_legacy_sse_app(state)
        async with LegacySSEClientTransport(
            "https://mcp.test/sse",
            transport=ASGIStreamingTransport(app),
        ) as transport:
            await transport.initialize()
            await state.sessions["1"].put(
                (
                    "message",
                    encode_json({"jsonrpc": "2.0", "id": "custom-id", "result": {"ok": True}, "error": None}).decode(),
                )
            )
            future = asyncio.get_running_loop().create_future()
            transport._pending["custom-id"] = future
            assert await asyncio.wait_for(future, timeout=2.0) == {"ok": True}
        return

    async with LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
    ) as transport:
        assert await transport.request("tools/list") == {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["sse_get", "post_request", "post_notify"])
async def test_legacy_sse_redirect_raises_url_policy_error_when_policy_set(stage: str) -> None:
    """When `url_policy` is configured, refused HTTP `3xx` redirects raise `URLPolicyError`."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            if stage == "sse_get":
                return httpx2.Response(302, headers={"location": "https://evil.example/sse"})
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /messages\n\n",
            )
        return httpx2.Response(307, headers={"location": "https://evil.example/post"})

    policy = OutboundURLPolicy(allowed_hosts=("mcp.test",))
    transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=httpx2.MockTransport(_handler),
        url_policy=policy,
        endpoint_timeout=10.0,
    )
    if stage == "sse_get":
        with pytest.raises(URLPolicyError, match="redirect"):
            async with transport:
                pass
    else:
        async with transport:
            with pytest.raises(URLPolicyError, match="redirect"):
                if stage == "post_request":
                    await transport.request("tools/list")
                else:
                    await transport.notify("notifications/initialized")


@pytest.mark.asyncio
async def test_legacy_sse_concurrent_close_during_connect_aborts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`close()` called concurrently during DNS check or endpoint wait aborts connection and cleans up."""
    import litestar_mcp.mcp.transports.legacy_sse as sse_mod

    policy = OutboundURLPolicy(allowed_hosts=("mcp.test",))
    dns_transport = LegacySSEClientTransport("https://mcp.test/sse", url_policy=policy)

    async def _racing_dns(_url: str, *, policy: OutboundURLPolicy) -> list[str]:
        await dns_transport.close()
        return ["93.184.216.34"]

    monkeypatch.setattr(sse_mod, "resolve_and_validate_url", _racing_dns)
    with pytest.raises(MCPClientError, match="closed while connecting"):
        async with dns_transport:
            pass
    assert dns_transport._owned_http_client is None
    assert dns_transport._sse_task is None

    state = _LegacySSEServerState()
    app = _build_legacy_sse_app(state)
    connect_transport = LegacySSEClientTransport(
        "https://mcp.test/sse",
        transport=ASGIStreamingTransport(app),
    )
    real_await_ready = LegacySSEClientTransport._await_endpoint_ready

    async def _racing_await_ready(self: LegacySSEClientTransport) -> None:
        await real_await_ready(self)
        await self.close()

    monkeypatch.setattr(LegacySSEClientTransport, "_await_endpoint_ready", _racing_await_ready)
    with pytest.raises(MCPClientError, match="closed while connecting"):
        async with connect_transport:
            pass
    assert connect_transport._owned_http_client is None
    assert connect_transport._sse_task is None
    assert connect_transport.post_endpoint is None

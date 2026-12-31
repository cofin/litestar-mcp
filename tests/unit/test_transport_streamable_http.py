"""Unit and in-process ASGI tests for `MCPClientTransport`, `BaseMCPClientTransport`, and `StreamableHTTPTransport`."""

import socket
from collections.abc import AsyncGenerator, Callable
from typing import Any

import httpx2
import pytest

from litestar_mcp.core.serialization import encode_json
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.content import MCPToolResult
from litestar_mcp.mcp.providers import RemoteMCPClient
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transports import BaseMCPClientTransport, MCPClientTransport, StreamableHTTPTransport
from litestar_mcp.mcp.transports.base import extract_tool_call_result


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "read_timeout"), [("tasks/result", None), ("tasks/get", 7.0)])
async def test_client_waits_for_tasks_result_without_a_read_timeout(method: str, read_timeout: float | None) -> None:
    """`tasks/result` answers when the task finishes, so only that call has no read limit."""
    timeouts: list[dict[str, float | None]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), timeout=7.0) as http:
        client = MCPStreamableHTTPClient("https://example.com/mcp", client=http, protocol_version="2025-11-25")
        await client.request(method, {"taskId": "task-1"})

    assert timeouts == [{"connect": 7.0, "read": read_timeout, "write": 7.0, "pool": 7.0}]


def _build_test_mcp_server() -> MCP:
    """Build an in-process Litestar `MCP` server exposing tools, resources, templates, and prompts."""
    server = MCP("transport-demo")

    @server.tool("sum_numbers", output_schema=True)
    async def sum_numbers(left: int, right: int) -> dict[str, Any]:
        """Add two integers and return structured JSON output."""
        return {"sum": left + right}

    @server.tool("greet")
    async def greet(name: str) -> str:
        """Return a plain text greeting."""
        return f"hello {name}"

    @server.tool("explode")
    async def explode(reason: str) -> MCPToolResult:
        """Return an MCP `isError: true` tool result."""
        return MCPToolResult(
            content=[{"type": "text", "text": f"tool failed: {reason}"}],
            is_error=True,
        )

    @server.tool("echo_header", output_schema=True)
    async def echo_header(mcp_context: MCPRequestContext) -> dict[str, Any]:
        """Return incoming `x-custom` and `authorization` headers seen by the server."""
        req = mcp_context.request
        headers = req.headers if req is not None else {}
        return {
            "x_custom": headers.get("x-custom"),
            "authorization": headers.get("authorization"),
        }

    @server.resource("demo://status", name="status", mime_type="application/json")
    async def status_resource() -> dict[str, Any]:
        """Return static service status JSON."""
        return {"healthy": True}

    @server.resource("demo://items/{item_id}", name="item_detail", mime_type="text/plain")
    async def item_detail(item_id: str) -> str:
        """Return plain-text detail for a dynamic resource URI."""
        return f"item:{item_id}"

    @server.prompt("summarize")
    async def summarize(topic: str) -> list[dict[str, Any]]:
        """Render a user prompt requesting a summary of `topic`."""
        return [{"role": "user", "content": {"type": "text", "text": f"Summarize {topic}"}}]

    @server.prompt("welcome")
    async def welcome() -> list[dict[str, Any]]:
        """Render a parameterless welcome prompt."""
        return [{"role": "user", "content": {"type": "text", "text": "Welcome aboard"}}]

    return server


class _InMemoryTransport(BaseMCPClientTransport):
    """Minimal concrete `BaseMCPClientTransport` subclass for pagination and base-mixin unit tests."""

    def __init__(self, responder: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        super().__init__()
        self._responder = responder
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def initialize(self, *, capabilities: Any = None) -> dict[str, Any]:
        return {"capabilities": {}}

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params) if params is not None else {}
        self.calls.append((method, payload))
        return self._responder(method, payload)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        return None


class _TrackingAuth(httpx2.Auth):
    """Minimal `httpx2.Auth` implementation tracking close calls and injecting a header."""

    def __init__(self, header_value: str) -> None:
        self._header_value = header_value
        self.closed = False

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = self._header_value
        yield request

    async def close(self) -> None:
        self.closed = True


def test_streamable_http_transport_satisfies_protocols_and_lazy_package_exports() -> None:
    """`StreamableHTTPTransport` satisfies `MCPClientTransport` and `RemoteMCPClient` and resolves via package exports."""
    import litestar_mcp.mcp.transports as transports_pkg

    transport = StreamableHTTPTransport("https://api.example.com/mcp")
    assert isinstance(transport, MCPClientTransport)
    assert isinstance(transport, RemoteMCPClient)
    assert isinstance(transport, BaseMCPClientTransport)
    assert transport.tools == []
    assert transport.server_capabilities == {}
    assert transport.server_info == {}

    assert set(transports_pkg.__all__) >= {
        "BaseMCPClientTransport",
        "MCPClientTransport",
        "StreamableHTTPTransport",
    }
    assert "StreamableHTTPTransport" in dir(transports_pkg)
    assert transports_pkg.StreamableHTTPTransport is StreamableHTTPTransport
    assert transports_pkg.BaseMCPClientTransport is BaseMCPClientTransport
    assert transports_pkg.MCPClientTransport is MCPClientTransport

    missing_name = "NonExistentTransport"
    with pytest.raises(
        AttributeError,
        match=r"module 'litestar_mcp\.mcp\.transports' has no attribute 'NonExistentTransport'",
    ):
        getattr(transports_pkg, missing_name)


async def _assert_tools_surface(transport: StreamableHTTPTransport) -> None:
    """Verify tool listing, cached `.tools`, structured/text calls, headers, and `isError` handling."""
    tools = await transport.list_tools()
    tool_names = {tool["name"] for tool in tools}
    assert {"sum_numbers", "greet", "explode", "echo_header"} <= tool_names
    assert transport.tools == tools

    assert await transport.call_tool("sum_numbers", {"left": 7, "right": 5}) == {"sum": 12}
    assert await transport.call_tool("greet", {"name": "Litestar"}) == "hello Litestar"
    echoed = await transport.call_tool("echo_header")
    assert echoed["x_custom"] == "from-transport"

    with pytest.raises(MCPClientError, match="tool failed: bad input") as exc_info:
        await transport.call_tool("explode", {"reason": "bad input"})
    assert isinstance(exc_info.value.data, dict)
    assert exc_info.value.data.get("isError") is True


async def _assert_resources_and_prompts_surface(transport: StreamableHTTPTransport) -> None:
    """Verify resource, template, prompt listing, read/render, and notification calls."""
    resources = await transport.list_resources()
    assert any(resource["uri"] == "demo://status" for resource in resources)

    templates = await transport.list_resource_templates()
    assert [tpl["uriTemplate"] for tpl in templates] == ["demo://items/{item_id}"]

    static_read = await transport.read_resource("demo://status")
    assert '"healthy":true' in static_read["contents"][0]["text"].replace(" ", "")

    template_read = await transport.read_resource("demo://items/99")
    assert template_read["contents"][0]["text"] == "item:99"

    prompts = await transport.list_prompts()
    assert {prompt["name"] for prompt in prompts} == {"summarize", "welcome"}

    rendered = await transport.get_prompt("summarize", {"topic": "MCP"})
    assert rendered["messages"][0]["content"]["text"] == "Summarize MCP"

    rendered_default = await transport.get_prompt("welcome")
    assert rendered_default["messages"][0]["content"]["text"] == "Welcome aboard"

    await transport.notify("notifications/roots/list_changed")


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_version", ["2026-07-28", "2025-11-25"])
async def test_streamable_http_transport_full_surface_over_asgi(protocol_version: str) -> None:
    """Live in-process `StreamableHTTPTransport` exercises handshake, all primitives, and session close."""
    server = _build_test_mcp_server()
    observed_methods: list[str] = []
    inner_transport = ASGIStreamingTransport(server.app)

    class _RecordingTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            observed_methods.append(request.method)
            return await inner_transport.handle_async_request(request)

        async def aclose(self) -> None:
            await inner_transport.aclose()

    policy = OutboundURLPolicy(allowed_hosts=("mcp.test",))
    transport = StreamableHTTPTransport(
        "https://mcp.test/mcp",
        transport=_RecordingTransport(),
        headers={"X-Custom": "from-transport"},
        url_policy=policy,
        protocol_version=protocol_version,
    )
    session_initially_none = transport.session_id is None
    assert session_initially_none

    async with transport:
        owned_client = transport._owned_http_client
        assert owned_client is not None
        assert owned_client.follow_redirects is False

        init_result = await transport.initialize()
        assert isinstance(init_result, dict)
        assert transport.protocol_version == protocol_version
        assert "tools" in transport.server_capabilities
        assert transport.server_info.get("name") == "transport-demo"

        if protocol_version == "2025-11-25":
            assert isinstance(transport.session_id, str)
            assert transport.session_id
        else:
            assert transport.session_id is None

        await _assert_tools_surface(transport)
        await _assert_resources_and_prompts_surface(transport)

    assert owned_client.is_closed is True
    await transport.close()
    assert transport._owned_http_client is None
    assert transport._mcp_client is None
    if protocol_version == "2025-11-25":
        assert observed_methods.count("DELETE") == 1
    else:
        assert "DELETE" not in observed_methods


@pytest.mark.asyncio
async def test_streamable_http_transport_lazy_open_and_explicit_close() -> None:
    """Calling an RPC without `async with` lazily opens the owned HTTP client and `close()` releases it."""
    server = _build_test_mcp_server()
    transport: MCPClientTransport = StreamableHTTPTransport(
        "https://mcp.test/mcp",
        transport=ASGIStreamingTransport(server.app),
    )
    assert isinstance(transport, StreamableHTTPTransport)
    try:
        greeting = await transport.call_tool("greet", {"name": "Lazy"})
        assert greeting == "hello Lazy"
        owned_client = transport._owned_http_client
        assert owned_client is not None
        assert owned_client.is_closed is False
    finally:
        await transport.close()

    assert owned_client.is_closed is True


@pytest.mark.parametrize(
    ("endpoint", "policy"),
    [
        ("https://api.example.com/mcp", OutboundURLPolicy()),
        ("https://evil.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("http://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://127.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("127.0.0.1",))),
        ("https://169.254.169.254/latest", OutboundURLPolicy(allowed_hosts=("169.254.169.254",))),
        ("https://10.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("10.0.0.1",))),
        ("https://[::1]/mcp", OutboundURLPolicy(allowed_hosts=("[::1]",))),
        (
            "https://[::ffff:169.254.169.254]/mcp",
            OutboundURLPolicy(allowed_hosts=("[::ffff:169.254.169.254]",)),
        ),
        ("https://localhost/mcp", OutboundURLPolicy(allowed_hosts=("localhost",))),
        ("https://user:pass@api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("ftp://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
    ],
)
def test_streamable_http_transport_url_policy_sync_rejection(endpoint: str, policy: OutboundURLPolicy) -> None:
    """`StreamableHTTPTransport.__init__` rejects disallowed schemes, private IPs, and unallowlisted hosts."""
    with pytest.raises(URLPolicyError):
        StreamableHTTPTransport(endpoint, url_policy=policy)


@pytest.mark.asyncio
@pytest.mark.parametrize("open_mode", ["aenter", "lazy_request"])
async def test_streamable_http_transport_dns_ssrf_rejection_on_open_and_lazy_rpc(
    monkeypatch: pytest.MonkeyPatch,
    open_mode: str,
) -> None:
    """Live DNS resolution to a private IP raises `URLPolicyError` on both `__aenter__` and lazy RPC open."""

    def _fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    policy = OutboundURLPolicy(allowed_hosts=("rebind.example.test",))
    transport = StreamableHTTPTransport("https://rebind.example.test/mcp", url_policy=policy)

    try:
        if open_mode == "aenter":
            with pytest.raises(URLPolicyError, match="disallowed IP"):
                async with transport:
                    pass
        else:
            with pytest.raises(URLPolicyError, match="disallowed IP"):
                await transport.request("tools/list", {})
        assert transport._owned_http_client is None
        assert transport._mcp_client is None
    finally:
        await transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "expected_exc"),
    [
        ("auth_and_token_provider", ValueError),
        ("client_and_auth", ValueError),
        ("client_and_token_provider", ValueError),
        ("client_and_transport", ValueError),
        ("timeout_zero", ValueError),
        ("timeout_negative", ValueError),
        ("timeout_nan", ValueError),
        ("timeout_inf", ValueError),
        ("timeout_bool", ValueError),
        ("bad_protocol_version", ValueError),
        ("non_callable_token_provider", TypeError),
        ("bad_url_policy", TypeError),
    ],
)
async def test_streamable_http_transport_constructor_validation(
    case_name: str,
    expected_exc: type[Exception],
) -> None:
    """Invalid or mutually exclusive constructor options fail fast instead of being silently ignored."""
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
            "transport": httpx2.MockTransport(lambda _req: httpx2.Response(200, json={"jsonrpc": "2.0", "result": {}})),
        },
        "timeout_zero": {"timeout": 0.0},
        "timeout_negative": {"timeout": -5.0},
        "timeout_nan": {"timeout": float("nan")},
        "timeout_inf": {"timeout": float("inf")},
        "timeout_bool": {"timeout": True},
        "bad_protocol_version": {"protocol_version": "1999-01-01"},
        "non_callable_token_provider": {"token_provider": "not-callable"},
        "bad_url_policy": {"url_policy": "not-a-policy"},
    }
    try:
        with pytest.raises(expected_exc):
            StreamableHTTPTransport("https://api.example.com/mcp", **cases[case_name])
    finally:
        if custom_client is not None:
            await custom_client.aclose()


def test_streamable_http_transport_rejects_empty_endpoint() -> None:
    """An empty or blank endpoint raises `ValueError` when no `url_policy` is supplied."""
    with pytest.raises(ValueError, match="endpoint"):
        StreamableHTTPTransport("   ")


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async_provider", [False, True])
async def test_streamable_http_transport_token_provider_injects_bearer_and_retries_once_on_401(
    is_async_provider: bool,
) -> None:
    """`token_provider` injects `Authorization: Bearer ...` and retries exactly once after HTTP 401."""
    issued_tokens = iter(["test-token-placeholder-expired", "test-token-placeholder-fresh"])
    seen_auth_headers: list[str | None] = []

    def _sync_provider() -> str:
        return next(issued_tokens)

    async def _async_provider() -> str:
        return next(issued_tokens)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        auth_header = request.headers.get("authorization")
        seen_auth_headers.append(auth_header)
        if auth_header == "Bearer test-token-placeholder-expired":
            return httpx2.Response(401, json={"error": {"code": -32000, "message": "expired"}})
        return httpx2.Response(
            200,
            content=encode_json({"jsonrpc": "2.0", "id": "1", "result": {"tools": [{"name": "ping"}]}}),
            headers={"content-type": "application/json"},
        )

    provider: Any = _async_provider if is_async_provider else _sync_provider
    async with StreamableHTTPTransport(
        "https://api.example.com/mcp",
        transport=httpx2.MockTransport(_handler),
        token_provider=provider,
    ) as transport:
        tools = await transport.list_tools()

    assert tools == [{"name": "ping"}]
    assert seen_auth_headers == [
        "Bearer test-token-placeholder-expired",
        "Bearer test-token-placeholder-fresh",
    ]


@pytest.mark.asyncio
async def test_streamable_http_transport_token_provider_does_not_loop_on_persistent_401() -> None:
    """A persistent 401 stops after a single retry instead of looping indefinitely."""
    attempts = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(
            401,
            content=encode_json({"jsonrpc": "2.0", "id": "1", "error": {"code": -32001, "message": "unauthorized"}}),
            headers={"content-type": "application/json"},
        )

    async with StreamableHTTPTransport(
        "https://api.example.com/mcp",
        transport=httpx2.MockTransport(_handler),
        token_provider=lambda: "test-token-placeholder",
    ) as transport:
        with pytest.raises(MCPClientError, match="unauthorized"):
            await transport.list_tools()

    assert attempts == 2


@pytest.mark.asyncio
async def test_streamable_http_transport_does_not_close_caller_client_or_auth() -> None:
    """Caller-supplied `httpx2.AsyncClient` and `httpx2.Auth` instances remain open after `close()`."""
    server = _build_test_mcp_server()
    custom_auth = _TrackingAuth("Bearer test-token-placeholder")
    async with StreamableHTTPTransport(
        "https://mcp.test/mcp",
        transport=ASGIStreamingTransport(server.app),
        auth=custom_auth,
    ) as auth_transport:
        echoed = await auth_transport.call_tool("echo_header")
        assert echoed["authorization"] == "Bearer test-token-placeholder"
    assert custom_auth.closed is False

    custom_client = httpx2.AsyncClient(transport=ASGIStreamingTransport(server.app))
    try:
        async with StreamableHTTPTransport(
            "https://mcp.test/mcp",
            client=custom_client,
            headers={"X-Custom": "via-custom-client"},
        ) as client_transport:
            echoed_custom = await client_transport.call_tool("echo_header")
            assert echoed_custom["x_custom"] == "via-custom-client"
        assert custom_client.is_closed is False
    finally:
        await custom_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "expected_exc"),
    [
        (OutboundURLPolicy(allowed_hosts=("api.example.com",)), URLPolicyError),
        (None, MCPClientError),
    ],
)
async def test_streamable_http_transport_refuses_redirects_without_following(
    policy: OutboundURLPolicy | None,
    expected_exc: type[Exception],
) -> None:
    """Internally owned clients set `follow_redirects=False` and refuse HTTP 3xx responses."""
    requested_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requested_urls.append(str(request.url))
        return httpx2.Response(302, headers={"location": "http://169.254.169.254/latest"}, json={})

    async with StreamableHTTPTransport(
        "https://api.example.com/mcp",
        transport=httpx2.MockTransport(_handler),
        url_policy=policy,
    ) as transport:
        with pytest.raises(expected_exc, match="redirect"):
            await transport.list_tools()

    assert requested_urls == ["https://api.example.com/mcp"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            {
                "structuredContent": {"ok": True, "count": 3},
                "content": [{"type": "text", "text": '{"ok": true, "count": 3}'}],
            },
            {"ok": True, "count": 3},
        ),
        (
            {"structuredContent": {}},
            {},
        ),
        (
            {"content": [{"type": "text", "text": "single block"}]},
            "single block",
        ),
        (
            {
                "content": [
                    {"type": "text", "text": "part one"},
                    {"type": "text", "text": "part two"},
                ]
            },
            [
                {"type": "text", "text": "part one"},
                {"type": "text", "text": "part two"},
            ],
        ),
        (
            {
                "content": [
                    {"type": "text", "text": "caption"},
                    {"type": "image", "mimeType": "image/png", "data": "AAAA"},
                ]
            },
            [
                {"type": "text", "text": "caption"},
                {"type": "image", "mimeType": "image/png", "data": "AAAA"},
            ],
        ),
        (
            {"content": []},
            [],
        ),
        (
            {"raw": 42},
            {"raw": 42},
        ),
    ],
)
def test_extract_tool_call_result_success_variants(response: dict[str, Any], expected: Any) -> None:
    """`extract_tool_call_result` matches `MCPStreamableHTTPClient.call_tool` unwrapping semantics."""
    assert extract_tool_call_result(response) == expected


@pytest.mark.parametrize(
    ("response", "expected_message"),
    [
        (
            {"isError": True, "content": [{"type": "text", "text": "boom"}]},
            "boom",
        ),
        (
            {
                "isError": True,
                "content": [
                    {"type": "text", "text": "line 1"},
                    {"type": "text", "text": "line 2"},
                ],
            },
            "line 1\nline 2",
        ),
        (
            {"isError": True, "content": [{"type": "image", "data": "AAAA"}]},
            "Tool execution failed",
        ),
        (
            {"isError": True},
            "Tool execution failed",
        ),
    ],
)
def test_extract_tool_call_result_is_error_raises_mcp_client_error(
    response: dict[str, Any],
    expected_message: str,
) -> None:
    """Truthy `isError` raises `MCPClientError` carrying the raw response in `data`."""
    with pytest.raises(MCPClientError) as exc_info:
        extract_tool_call_result(response)
    assert str(exc_info.value) == expected_message
    assert exc_info.value.data == response


@pytest.mark.asyncio
async def test_base_transport_pagination_follows_cursors_and_breaks_cycles() -> None:
    """`BaseMCPClientTransport._paginate` collects all cursor pages and stops on empty or repeated cursors."""
    tool_pages: dict[str | None, dict[str, Any]] = {
        None: {"tools": [{"name": "t1"}], "nextCursor": "c1"},
        "c1": {"tools": [{"name": "t2"}], "nextCursor": "c2"},
        "c2": {"tools": [{"name": "t3"}]},
    }
    resource_pages: dict[str | None, dict[str, Any]] = {
        None: {"resources": [{"uri": "r://1"}], "nextCursor": "loop"},
        "loop": {"resources": [{"uri": "r://2"}], "nextCursor": "loop"},
    }
    prompt_pages: dict[str | None, dict[str, Any]] = {
        None: {"prompts": [{"name": "p1"}], "nextCursor": ""},
    }

    def _responder(method: str, params: dict[str, Any]) -> dict[str, Any]:
        cursor = params.get("cursor")
        if method == "tools/list":
            return tool_pages[cursor]
        if method == "resources/list":
            return resource_pages[cursor]
        if method == "prompts/list":
            return prompt_pages[cursor]
        return {}

    transport = _InMemoryTransport(_responder)
    tools = await transport.list_tools()
    assert [tool["name"] for tool in tools] == ["t1", "t2", "t3"]
    assert transport.tools == tools

    resources = await transport.list_resources()
    assert [res["uri"] for res in resources] == ["r://1", "r://2"]

    prompts = await transport.list_prompts()
    assert [prompt["name"] for prompt in prompts] == ["p1"]


@pytest.mark.asyncio
async def test_base_transport_pagination_caps_at_1000_pages() -> None:
    """`BaseMCPClientTransport._paginate` enforces the 1,000-page ceiling against unbounded cursor chains."""
    page_counter = 0

    def _infinite_responder(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        nonlocal page_counter
        page_counter += 1
        return {"tools": [{"name": f"t{page_counter}"}], "nextCursor": f"cursor-{page_counter}"}

    transport = _InMemoryTransport(_infinite_responder)
    tools = await transport.list_tools()
    assert page_counter == 1000
    assert len(tools) == 1000


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            {"structuredContent": None, "content": [{"type": "text", "text": "fallback"}]},
            "fallback",
        ),
        (
            {"structuredContent": None, "content": [{"type": "image", "data": "AAAA"}]},
            [{"type": "image", "data": "AAAA"}],
        ),
        (
            {"structuredContent": None},
            {"structuredContent": None},
        ),
    ],
)
def test_extract_tool_call_result_ignores_null_structured_content(
    response: dict[str, Any],
    expected: Any,
) -> None:
    """Explicit `structuredContent: None` falls back to `content` blocks or raw response."""
    assert extract_tool_call_result(response) == expected


@pytest.mark.asyncio
async def test_streamable_http_transport_concurrent_close_during_open_closes_client_and_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`close()` racing with `_ensure_open()` closes newly created clients inside a shielded scope and raises."""
    import litestar_mcp.mcp.transports.streamable_http as sh_mod

    policy = OutboundURLPolicy(allowed_hosts=("api.example.com",))
    dns_transport = StreamableHTTPTransport("https://api.example.com/mcp", url_policy=policy)

    async def _racing_dns(_url: str, *, policy: OutboundURLPolicy) -> list[str]:
        await dns_transport.close()
        return ["93.184.216.34"]

    monkeypatch.setattr(sh_mod, "resolve_and_validate_url", _racing_dns)
    with pytest.raises(MCPClientError, match="closed while opening"):
        async with dns_transport:
            pass
    assert dns_transport._owned_http_client is None
    assert dns_transport._mcp_client is None

    from litestar_mcp.mcp.client import MCPStreamableHTTPClient

    server = _build_test_mcp_server()
    open_transport = StreamableHTTPTransport(
        "https://mcp.test/mcp",
        transport=ASGIStreamingTransport(server.app),
    )
    created_http_clients: list[httpx2.AsyncClient] = []
    real_aenter = MCPStreamableHTTPClient.__aenter__

    async def _racing_aenter(self: Any) -> Any:
        client = await real_aenter(self)
        if self._client is not None:
            created_http_clients.append(self._client)
        await open_transport.close()
        return client

    monkeypatch.setattr(MCPStreamableHTTPClient, "__aenter__", _racing_aenter)
    with pytest.raises(MCPClientError, match="closed while opening"):
        async with open_transport:
            pass
    assert len(created_http_clients) == 1
    assert created_http_clients[0].is_closed is True
    assert open_transport._owned_http_client is None
    assert open_transport._mcp_client is None

"""Unit and in-process ASGI tests for remote MCP proxying, SSRF guards, and header forwarding."""

import ast
import asyncio
import copy
import socket
import tokenize
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from litestar import Request
from litestar.datastructures import Headers

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCErrorException
from litestar_mcp.mcp import proxy as proxy_module
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.content import MCPToolResult
from litestar_mcp.mcp.providers import Provider, ProxyProvider, RemoteMCPClient, ScopedProvider
from litestar_mcp.mcp.proxy import (
    HeaderForwardingPolicy,
    OutboundURLPolicy,
    ProxyConfig,
    URLPolicyError,
    create_proxy,
    resolve_forwarded_headers,
)
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transforms import ToolTransform

_FORBIDDEN_HEADER_NAMES: tuple[str, ...] = (
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "upgrade",
    "cookie",
    "accept",
    "content-type",
    "mcp-session-id",
    "mcp-method",
    "mcp-name",
    "mcp-protocol-version",
    "mcp-param-evil",
    "mcp-param-tenant",
)


def _make_request_context(
    headers: dict[str, str] | list[tuple[bytes, bytes]] | None = None,
    *,
    client_id: str = "client-1",
    owner_id: str | None = "owner-1",
) -> MCPRequestContext:
    """Build an `MCPRequestContext` backed by a real Litestar `Request` with `headers`."""
    raw_pairs: list[tuple[bytes, bytes]]
    if headers is None:
        raw_pairs = []
    elif isinstance(headers, dict):
        raw_pairs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    else:
        raw_pairs = list(headers)
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": raw_pairs,
        "client": ("127.0.0.1", 12345),
        "server": ("gateway.test", 443),
    }
    request: Request[Any, Any, Any] = Request(cast("Any", scope))
    return MCPRequestContext(client_id=client_id, owner_id=owner_id, request=request)


class _StubRequest:
    """Minimal request stub exposing a raw header mapping for CRLF edge-case tests."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


class _FakeRemoteClient:
    """In-memory `RemoteMCPClient` recording RPC requests for client-target proxy tests."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        recorded = copy.deepcopy(params) if params is not None else {}
        self.calls.append((method, recorded))
        return self._handler(method, recorded)


def _build_remote_mcp_server(*, delay_seconds: float = 0.0) -> MCP:
    """Build a real in-process Litestar `MCP` server exposing tools, resources, templates, and prompts."""
    server = MCP("remote-billing")

    @server.tool("create_invoice", output_schema=True)
    async def create_invoice(customer_id: str, amount_cents: int) -> dict[str, Any]:
        """Create a billing invoice and return structured confirmation."""
        return {"invoice_id": f"inv-{customer_id}", "amount_cents": amount_cents, "paid": False}

    @server.tool("failing_tool")
    async def failing_tool(reason: str) -> MCPToolResult:
        """Return an MCP `isError: true` tool result."""
        return MCPToolResult(
            content=[{"type": "text", "text": f"upstream failure: {reason}"}],
            is_error=True,
        )

    @server.tool("echo_headers", output_schema=True)
    async def echo_headers(mcp_context: MCPRequestContext, tag: str = "") -> dict[str, Any]:
        """Echo selected incoming HTTP headers back to the caller."""
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        req = mcp_context.request
        headers = req.headers if req is not None else {}
        return {
            "tag": tag,
            "x_tenant_id": headers.get("x-tenant-id"),
            "authorization": headers.get("authorization"),
            "x_static": headers.get("x-static"),
            "cookie": headers.get("cookie"),
            "x_unlisted": headers.get("x-unlisted"),
            "host": headers.get("host"),
            "mcp_session_id": headers.get("mcp-session-id"),
        }

    @server.resource("billing://ledger", name="ledger", mime_type="application/json")
    async def ledger() -> dict[str, Any]:
        """Return static billing ledger summary."""
        return {"currency": "USD", "entries": 2}

    @server.resource("billing://invoices/{invoice_id}", name="invoice_detail", mime_type="text/plain")
    async def invoice_detail(invoice_id: str) -> str:
        """Return plain-text invoice detail for a template URI."""
        return f"invoice:{invoice_id}:open"

    @server.prompt("summarize_invoice")
    async def summarize_invoice(invoice_id: str) -> list[dict[str, Any]]:
        """Build a prompt requesting an invoice summary."""
        return [
            {
                "role": "user",
                "content": {"type": "text", "text": f"Summarize invoice {invoice_id}"},
            }
        ]

    return server


@pytest.mark.parametrize(
    ("target", "kwargs"),
    [
        ("https://remote.example.com/mcp", {}),
        ("https://remote.example.com/mcp", {"allowed_hosts": ()}),
        ("https://remote.example.com/mcp", {"allowed_hosts": ("other.example.com",)}),
        ("http://remote.example.com/mcp", {"allowed_hosts": ("remote.example.com",)}),
        ("https://127.0.0.1/mcp", {"allowed_hosts": ("127.0.0.1",)}),
        ("https://169.254.169.254/mcp", {"allowed_hosts": ("169.254.169.254",)}),
        ("https://10.0.0.1/mcp", {"allowed_hosts": ("10.0.0.1",)}),
        ("https://[::1]/mcp", {"allowed_hosts": ("[::1]",)}),
        ("https://[::ffff:169.254.169.254]/mcp", {"allowed_hosts": ("[::ffff:169.254.169.254]",)}),
        ("https://localhost/mcp", {"allowed_hosts": ("localhost",)}),
        ("https://user:pass@remote.example.com/mcp", {"allowed_hosts": ("remote.example.com",)}),
        ("ftp://remote.example.com/mcp", {"allowed_hosts": ("remote.example.com",)}),
    ],
)
def test_create_proxy_fails_closed_on_disallowed_urls(target: str, kwargs: dict[str, Any]) -> None:
    """`create_proxy` rejects missing allowlists, insecure HTTP, private IPs, and unallowlisted hosts."""
    with pytest.raises(URLPolicyError):
        create_proxy(target, **kwargs)


@pytest.mark.parametrize(
    ("target", "kwargs"),
    [
        (
            "http://remote.example.com/mcp",
            {"allowed_hosts": ("remote.example.com",), "allow_insecure_http": True},
        ),
        (
            "http://127.0.0.1:9000/mcp",
            {
                "allowed_hosts": ("127.0.0.1:9000",),
                "allow_insecure_http": True,
                "allow_private_networks": True,
            },
        ),
        (
            "https://remote.example.com/mcp",
            {"url_policy": OutboundURLPolicy(allowed_hosts=("remote.example.com",))},
        ),
    ],
)
def test_create_proxy_accepts_explicitly_permitted_urls(target: str, kwargs: dict[str, Any]) -> None:
    """`create_proxy` accepts URLs only when explicitly opted in by allowlist and policy flags."""
    proxy = create_proxy(target, **kwargs)
    assert isinstance(proxy, ProxyProvider)
    assert isinstance(proxy, Provider)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
async def test_create_proxy_blocks_redirects_without_following(status_code: int) -> None:
    """`create_proxy` configures `follow_redirects=False` and refuses `3xx` redirects to internal hosts."""
    visited_urls: list[str] = []

    def _redirect_handler(request: httpx2.Request) -> httpx2.Response:
        visited_urls.append(str(request.url))
        return httpx2.Response(
            status_code,
            headers={"location": "http://169.254.169.254/latest/meta-data/"},
            json={"jsonrpc": "2.0", "id": "fake", "result": {"tools": []}},
        )

    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        transport=httpx2.MockTransport(_redirect_handler),
    )
    try:
        with pytest.raises(URLPolicyError, match=f"HTTP {status_code}"):
            await proxy.list_tools()
    finally:
        await cast("ProxyProvider", proxy).close()

    assert visited_urls == ["https://remote.test/mcp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved_ip", ["169.254.169.254", "127.0.0.1", "10.0.0.42", "::1"])
async def test_create_proxy_blocks_dns_rebinding_in_live_network_mode(
    monkeypatch: pytest.MonkeyPatch,
    resolved_ip: str,
) -> None:
    """When `transport is None`, `resolve_and_validate_url` blocks DNS answers resolving to private IPs."""
    family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET
    addr: tuple[Any, ...] = (resolved_ip, 443, 0, 0) if family is socket.AF_INET6 else (resolved_ip, 443)

    def _fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(family, socket.SOCK_STREAM, 6, "", addr)]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    proxy = create_proxy("https://rebind.example.test/mcp", allowed_hosts=("rebind.example.test",))
    try:
        with pytest.raises(URLPolicyError, match="disallowed IP"):
            await proxy.list_tools()
    finally:
        await cast("ProxyProvider", proxy).close()


@pytest.mark.asyncio
async def test_create_proxy_live_in_process_asgi_full_surface() -> None:
    """Live in-process proxy over `ASGIStreamingTransport` forwards tools, resources, templates, and prompts."""
    backend = _build_remote_mcp_server()
    proxy = create_proxy(
        "https://remote.test/mcp",
        name="remote_billing",
        allowed_hosts=("remote.test",),
        transport=ASGIStreamingTransport(backend.app),
    )
    assert isinstance(proxy, ProxyProvider)
    assert proxy.name == "remote_billing"

    try:
        tools = await proxy.list_tools()
        tool_names = [t.name for t in tools]
        assert "create_invoice" in tool_names
        assert "failing_tool" in tool_names
        assert all(t.source_provider == "remote_billing" for t in tools)

        created = await proxy.call_tool("create_invoice", {"customer_id": "acme", "amount_cents": 2500})
        assert created["isError"] is False
        assert created["structuredContent"] == {
            "invoice_id": "inv-acme",
            "amount_cents": 2500,
            "paid": False,
        }

        failed = await proxy.call_tool("failing_tool", {"reason": "card declined"})
        assert failed["isError"] is True
        assert failed["content"][0]["text"] == "upstream failure: card declined"

        resources = await proxy.list_resources()
        assert "billing://ledger" in [r.uri for r in resources]

        templates = await proxy.list_resource_templates()
        assert [tpl.uri_template for tpl in templates] == ["billing://invoices/{invoice_id}"]

        static_read = await proxy.read_resource("billing://ledger")
        assert '"currency":"USD"' in static_read["contents"][0]["text"].replace(" ", "")

        template_read = await proxy.read_resource("billing://invoices/42")
        assert template_read["contents"][0]["text"] == "invoice:42:open"

        prompts = await proxy.list_prompts()
        assert [p.name for p in prompts] == ["summarize_invoice"]

        rendered = await proxy.get_prompt("summarize_invoice", {"invoice_id": "42"})
        assert rendered["messages"][0]["content"]["text"] == "Summarize invoice 42"
    finally:
        await proxy.close()
        await proxy.close()

    with pytest.raises(RuntimeError, match="closed"):
        await proxy.list_tools()


@pytest.mark.asyncio
async def test_create_proxy_legacy_2025_session_mode_initializes_and_terminates_cleanly() -> None:
    """When `protocol_version='2025-11-25'`, each RPC initializes and terminates a session on the shared pool."""
    backend = _build_remote_mcp_server()
    observed_methods: list[str] = []
    inner_transport = ASGIStreamingTransport(backend.app)

    class _RecordingTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            observed_methods.append(request.method)
            return await inner_transport.handle_async_request(request)

        async def aclose(self) -> None:
            await inner_transport.aclose()

    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        protocol_version="2025-11-25",
        transport=_RecordingTransport(),
    )
    try:
        tools = await proxy.list_tools()
        assert any(t.name == "create_invoice" for t in tools)
        result = await proxy.call_tool("create_invoice", {"customer_id": "legacy", "amount_cents": 100})
        assert result["structuredContent"]["invoice_id"] == "inv-legacy"
    finally:
        await cast("ProxyProvider", proxy).close()

    assert observed_methods.count("DELETE") == 2


@pytest.mark.asyncio
async def test_resolve_forwarded_headers_default_forwards_nothing() -> None:
    """Default `HeaderForwardingPolicy` fails closed and forwards zero headers."""
    ctx = _make_request_context(
        {
            "x-tenant-id": "tenant-1",
            "authorization": "Bearer test-token-placeholder",
            "cookie": "session=abc",
            "host": "gateway.test",
            "mcp-session-id": "sess-1",
        }
    )
    resolved = await resolve_forwarded_headers(HeaderForwardingPolicy(), ctx)
    assert resolved == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("forbidden_name", _FORBIDDEN_HEADER_NAMES)
async def test_resolve_forwarded_headers_strips_forbidden_headers_everywhere(forbidden_name: str) -> None:
    """Hop-by-hop and MCP framing headers are stripped from both incoming and `static_headers`."""
    policy = HeaderForwardingPolicy(
        allowed_headers=("x-tenant-id", forbidden_name),
        static_headers={"X-Static": "ok", forbidden_name.title(): "blocked"},
    )
    ctx = _make_request_context({"x-tenant-id": "tenant-a", forbidden_name: "spoofed"})
    resolved = await resolve_forwarded_headers(policy, ctx)
    assert resolved == {"X-Static": "ok", "x-tenant-id": "tenant-a"}
    assert forbidden_name not in {k.lower() for k in resolved}


@pytest.mark.asyncio
async def test_resolve_forwarded_headers_blocks_authorization_without_explicit_opt_in() -> None:
    """Listing `authorization` in `allowed_headers` does not bypass `forward_authorization=False`."""
    ctx = _make_request_context({"authorization": "Bearer test-token-placeholder", "x-tenant-id": "t1"})
    policy = HeaderForwardingPolicy(allowed_headers=("authorization", "x-tenant-id"), forward_authorization=False)
    resolved = await resolve_forwarded_headers(policy, ctx)
    assert resolved == {"x-tenant-id": "t1"}


@pytest.mark.asyncio
async def test_resolve_forwarded_headers_strips_connection_nominated_hop_headers() -> None:
    """Headers nominated by an incoming `Connection` header are stripped as hop-by-hop."""
    ctx = _make_request_context(
        {
            "connection": "keep-alive, x-hop-secret",
            "x-hop-secret": "should-drop",
            "x-tenant-id": "tenant-ok",
        }
    )
    policy = HeaderForwardingPolicy(allowed_headers=("x-hop-secret", "x-tenant-id"))
    resolved = await resolve_forwarded_headers(policy, ctx)
    assert resolved == {"x-tenant-id": "tenant-ok"}


@pytest.mark.asyncio
async def test_resolve_forwarded_headers_merges_multiple_allowed_values() -> None:
    """Repeated incoming allowed headers are joined cleanly while preserving case-insensitive dedup."""
    ctx = _make_request_context(
        [(b"x-tenant-id", b"t1"), (b"x-tenant-id", b"t2")],
    )
    policy = HeaderForwardingPolicy(
        allowed_headers=("x-tenant-id",),
        static_headers={"X-Tenant-Id": "default"},
    )
    resolved = await resolve_forwarded_headers(policy, ctx)
    assert resolved == {"x-tenant-id": "t1, t2"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "context", "token_provider"),
    [
        (HeaderForwardingPolicy(static_headers={"X-Bad\r\n": "v"}), None, None),
        (HeaderForwardingPolicy(static_headers={"X-Good": "val\r\nInjected: 1"}), None, None),
        (HeaderForwardingPolicy(static_headers={"Host": "evil\nX-Inject: 1"}), None, None),
        (HeaderForwardingPolicy(allowed_headers=("x-bad\nname",)), None, None),
        (HeaderForwardingPolicy(auth_header_name="X-Auth\r\n"), None, None),
        (HeaderForwardingPolicy(auth_header_name="Cookie"), None, None),
        (HeaderForwardingPolicy(token_prefix="Bearer\r\n "), None, None),
        (
            HeaderForwardingPolicy(allowed_headers=("x-tenant-id",)),
            MCPRequestContext(
                client_id="c1",
                owner_id=None,
                request=cast("Any", _StubRequest({"x-tenant-id": "acme\r\nX-Evil: 1"})),
            ),
            None,
        ),
        (
            HeaderForwardingPolicy(forward_authorization=True),
            MCPRequestContext(
                client_id="c1",
                owner_id=None,
                request=cast("Any", _StubRequest({"authorization": "Bearer bad\ntoken"})),
            ),
            None,
        ),
        (HeaderForwardingPolicy(), None, lambda: "test-token-placeholder\r\nX-Evil: 1"),
    ],
)
async def test_resolve_forwarded_headers_rejects_crlf_and_invalid_headers(
    policy: HeaderForwardingPolicy,
    context: MCPRequestContext | None,
    token_provider: Callable[[], Any] | None,
) -> None:
    """CR/LF, NUL, or invalid header names/values raise `ValueError` before sending."""
    with pytest.raises(ValueError):
        await resolve_forwarded_headers(policy, context, token_provider=token_provider)


@pytest.mark.asyncio
async def test_create_proxy_header_forwarding_and_concurrent_authorization_isolation() -> None:
    """Concurrent requests with `forward_authorization=True` never leak credentials across tenants."""
    backend = _build_remote_mcp_server(delay_seconds=0.03)
    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        header_policy=HeaderForwardingPolicy(
            allowed_headers=("x-tenant-id", "cookie", "host", "mcp-session-id"),
            forward_authorization=True,
            static_headers={"X-Static": "gw-1", "Cookie": "static-drop=1", "Host": "spoof.test"},
        ),
        transport=ASGIStreamingTransport(backend.app),
    )

    ctx_a = _make_request_context(
        {
            "x-tenant-id": "tenant-alpha",
            "authorization": "Bearer test-token-placeholder-alpha",
            "cookie": "sid=secret-alpha",
            "host": "gateway.test",
            "mcp-session-id": "caller-session-a",
            "x-unlisted": "drop-me",
        },
        client_id="client-a",
        owner_id="owner-a",
    )
    ctx_b = _make_request_context(
        {
            "x-tenant-id": "tenant-beta",
            "authorization": "Bearer test-token-placeholder-beta",
            "cookie": "sid=secret-beta",
            "host": "gateway.test",
            "mcp-session-id": "caller-session-b",
            "x-unlisted": "drop-me-too",
        },
        client_id="client-b",
        owner_id="owner-b",
    )

    try:
        res_a, res_b = await asyncio.gather(
            proxy.call_tool("echo_headers", {"tag": "a"}, ctx_a),
            proxy.call_tool("echo_headers", {"tag": "b"}, ctx_b),
        )
    finally:
        await cast("ProxyProvider", proxy).close()

    assert res_a["structuredContent"] == {
        "tag": "a",
        "x_tenant_id": "tenant-alpha",
        "authorization": "Bearer test-token-placeholder-alpha",
        "x_static": "gw-1",
        "cookie": None,
        "x_unlisted": None,
        "host": "remote.test",
        "mcp_session_id": None,
    }
    assert res_b["structuredContent"] == {
        "tag": "b",
        "x_tenant_id": "tenant-beta",
        "authorization": "Bearer test-token-placeholder-beta",
        "x_static": "gw-1",
        "cookie": None,
        "x_unlisted": None,
        "host": "remote.test",
        "mcp_session_id": None,
    }


@pytest.mark.asyncio
async def test_create_proxy_shared_client_never_leaks_set_cookie_between_callers() -> None:
    """Upstream `Set-Cookie` responses on the shared `httpx2.AsyncClient` never leak onto subsequent calls."""
    seen_cookies: list[str | None] = []

    def _cookie_handler(request: httpx2.Request) -> httpx2.Response:
        seen_cookies.append(request.headers.get("cookie"))
        return httpx2.Response(
            200,
            headers={"set-cookie": "session=tenant-a-secret; Path=/"},
            json={"jsonrpc": "2.0", "id": "1", "result": {"tools": []}},
        )

    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        transport=httpx2.MockTransport(_cookie_handler),
    )
    try:
        await proxy.list_tools(_make_request_context(client_id="a", owner_id="a"))
        await proxy.list_tools(_make_request_context(client_id="b", owner_id="b"))
    finally:
        await cast("ProxyProvider", proxy).close()

    assert seen_cookies == [None, None]


@pytest.mark.asyncio
async def test_create_proxy_async_and_sync_token_provider_injects_bearer_header() -> None:
    """Async and sync `token_provider` callables inject `Authorization: Bearer ...` and override caller auth."""
    backend = _build_remote_mcp_server()
    counter = 0

    async def _async_token() -> str:
        nonlocal counter
        counter += 1
        return f"test-token-placeholder-{counter}"

    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        header_policy=HeaderForwardingPolicy(forward_authorization=True),
        token_provider=_async_token,
        transport=ASGIStreamingTransport(backend.app),
    )
    ctx = _make_request_context({"authorization": "Bearer caller-ignored"})
    try:
        first = await proxy.call_tool("echo_headers", {"tag": "first"}, ctx)
        second = await proxy.call_tool("echo_headers", {"tag": "second"}, ctx)
    finally:
        await cast("ProxyProvider", proxy).close()

    assert first["structuredContent"]["authorization"] == "Bearer test-token-placeholder-1"
    assert second["structuredContent"]["authorization"] == "Bearer test-token-placeholder-2"

    sync_headers = await resolve_forwarded_headers(
        HeaderForwardingPolicy(auth_header_name="X-Api-Key", token_prefix="Key "),
        None,
        token_provider=lambda: "test-token-placeholder",
    )
    assert sync_headers == {"X-Api-Key": "Key test-token-placeholder"}

    class _AwaitableProvider:
        def __call__(self) -> Any:
            return _async_token()

    callable_headers = await resolve_forwarded_headers(
        HeaderForwardingPolicy(),
        None,
        token_provider=_AwaitableProvider(),
    )
    assert callable_headers == {"Authorization": "Bearer test-token-placeholder-3"}


@pytest.mark.asyncio
async def test_create_proxy_namespace_and_inner_transforms_prefix_and_reverse_route() -> None:
    """`namespace='billing'` prefixes tools, resources, templates, and prompts after inner transforms."""
    backend = _build_remote_mcp_server()
    proxy = create_proxy(
        "https://remote.test/mcp",
        allowed_hosts=("remote.test",),
        namespace="billing",
        transforms=(ToolTransform("create_invoice", name="issue_invoice"),),
        transport=ASGIStreamingTransport(backend.app),
    )
    assert isinstance(proxy, ScopedProvider)
    assert proxy.name == "billing"

    try:
        tools = await proxy.list_tools()
        tool_names = [t.name for t in tools]
        assert "billing_issue_invoice" in tool_names
        assert "billing_failing_tool" in tool_names
        assert "create_invoice" not in tool_names

        result = await proxy.call_tool("billing_issue_invoice", {"customer_id": "co", "amount_cents": 999})
        assert result["structuredContent"]["invoice_id"] == "inv-co"

        with pytest.raises(JSONRPCErrorException) as unprefixed_exc:
            await proxy.call_tool("create_invoice", {"customer_id": "co", "amount_cents": 1})
        assert unprefixed_exc.value.error.code == INVALID_PARAMS

        resources = await proxy.list_resources()
        assert "billing://billing/ledger" in [r.uri for r in resources]
        res_out = await proxy.read_resource("billing://billing/ledger")
        assert '"currency":"USD"' in res_out["contents"][0]["text"].replace(" ", "")

        templates = await proxy.list_resource_templates()
        assert [tpl.uri_template for tpl in templates] == ["billing://billing/invoices/{invoice_id}"]
        tpl_out = await proxy.read_resource("billing://billing/invoices/77")
        assert tpl_out["contents"][0]["text"] == "invoice:77:open"

        prompts = await proxy.list_prompts()
        assert [p.name for p in prompts] == ["billing_summarize_invoice"]
        prompt_out = await proxy.get_prompt("billing_summarize_invoice", {"invoice_id": "77"})
        assert prompt_out["messages"][0]["content"]["text"] == "Summarize invoice 77"
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_create_proxy_accepts_remote_mcp_client_target() -> None:
    """`create_proxy` accepts any `RemoteMCPClient` implementation and composes optional `namespace`."""
    fake = _FakeRemoteClient(
        lambda method, params: (
            {"tools": [{"name": "ping", "description": "Ping"}]}
            if method == "tools/list"
            else {"content": [{"type": "text", "text": f"pong:{params['name']}"}], "isError": False}
        )
    )
    assert isinstance(fake, RemoteMCPClient)
    proxy = create_proxy(fake, name="stdio_remote", namespace="ops")
    assert isinstance(proxy, ScopedProvider)
    assert proxy.name == "stdio_remote"

    tools = await proxy.list_tools()
    assert [t.name for t in tools] == ["ops_ping"]
    out = await proxy.call_tool("ops_ping", {})
    assert out["content"][0]["text"] == "pong:ping"
    await proxy.close()


@pytest.mark.parametrize(
    ("bad_kwargs", "exc_type"),
    [
        ({"endpoint": ""}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "name": "   "}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "timeout": 0}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "timeout": -1.0}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "timeout": float("inf")}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "timeout": True}, ValueError),
        ({"endpoint": "https://remote.test/mcp", "protocol_version": "1999-01-01"}, ValueError),
    ],
)
def test_proxy_config_validates_fields(bad_kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """`ProxyConfig` rejects invalid endpoint, name, timeout, and protocol version values."""
    with pytest.raises(exc_type):
        ProxyConfig(**bad_kwargs)


@pytest.mark.asyncio
async def test_resolve_forwarded_headers_rejects_ambiguous_duplicate_authorization() -> None:
    """Conflicting duplicate incoming `Authorization` headers raise `ValueError`."""
    ctx = _make_request_context(
        [
            (b"authorization", b"Bearer test-token-placeholder-1"),
            (b"authorization", b"Bearer test-token-placeholder-2"),
        ]
    )
    with pytest.raises(ValueError, match="Ambiguous duplicate"):
        await resolve_forwarded_headers(HeaderForwardingPolicy(forward_authorization=True), ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "context", "token_provider"),
    [
        ("not-a-policy", None, None),
        (HeaderForwardingPolicy(), None, "not-callable"),
        (HeaderForwardingPolicy(allowed_headers=cast("Any", "x-tenant-id")), None, None),
        (HeaderForwardingPolicy(static_headers=cast("Any", ["bad"])), None, None),
        (HeaderForwardingPolicy(static_headers=cast("Any", {123: "val"})), None, None),
        (HeaderForwardingPolicy(static_headers=cast("Any", {"X-Val": 123})), None, None),
        (HeaderForwardingPolicy(), None, lambda: cast("Any", 999)),
    ],
)
async def test_resolve_forwarded_headers_rejects_invalid_types(
    policy: Any,
    context: MCPRequestContext | None,
    token_provider: Any,
) -> None:
    """Invalid policy, header, or token types raise `TypeError`."""
    with pytest.raises(TypeError):
        await resolve_forwarded_headers(policy, context, token_provider=token_provider)


@pytest.mark.parametrize(
    ("target", "kwargs", "exc_type"),
    [
        (123, {}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": "remote.test"}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": (123,)}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "url_policy": "bad"}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "header_policy": "bad"}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "transforms": "bad"}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "transforms": ("not-a-transform",)}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "token_provider": 42}, TypeError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "name": "  "}, ValueError),
        ("https://remote.test/mcp", {"allowed_hosts": ("remote.test",), "namespace": ""}, ValueError),
        (
            "https://remote.test/mcp",
            {
                "allowed_hosts": ("remote.test",),
                "header_policy": HeaderForwardingPolicy(static_headers={"X-Bad": "a\r\nb"}),
            },
            ValueError,
        ),
    ],
)
def test_create_proxy_validates_arguments(
    target: Any,
    kwargs: dict[str, Any],
    exc_type: type[Exception],
) -> None:
    """`create_proxy` rejects invalid target types, bare strings, empty names, and CRLF static headers."""
    with pytest.raises(exc_type):
        create_proxy(target, **kwargs)


def test_proxy_module_source_hygiene_and_exports() -> None:
    """Verify `litestar_mcp/mcp/proxy.py` omits `from __future__ import annotations`, has zero `#` comments, and exports contracts."""
    expected_exports = {
        "HeaderForwardingPolicy",
        "OutboundURLPolicy",
        "ProxyConfig",
        "ProxyProvider",
        "URLPolicyError",
        "create_proxy",
        "resolve_forwarded_headers",
    }
    assert set(proxy_module.__all__) == expected_exports

    source_path = Path(proxy_module.__file__)
    text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(source_path))
    has_future_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    assert not has_future_annotations
    with source_path.open("rb") as handle:
        comments = [tok for tok in tokenize.tokenize(handle.readline) if tok.type == tokenize.COMMENT]
    assert comments == []
    assert isinstance(Headers(), dict) is False


@pytest.mark.asyncio
async def test_create_proxy_concurrent_close_never_leaks_shared_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent `close()` during header resolution prevents `_get_shared_client()` from creating a client."""
    created_clients: list[httpx2.AsyncClient] = []
    original_async_client = httpx2.AsyncClient

    def _tracking_client(*args: Any, **kwargs: Any) -> httpx2.AsyncClient:
        client = original_async_client(*args, **kwargs)
        created_clients.append(client)
        return client

    monkeypatch.setattr(httpx2, "AsyncClient", _tracking_client)

    proxy = cast(
        "ProxyProvider",
        create_proxy(
            "https://remote.test/mcp",
            allowed_hosts=("remote.test",),
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(200, json={"jsonrpc": "2.0", "id": "1", "result": {"tools": []}})
            ),
        ),
    )

    gate = asyncio.Event()

    async def _slow_token() -> str:
        gate.set()
        await asyncio.sleep(0.05)
        return "test-token-placeholder"

    slow_proxy = cast(
        "ProxyProvider",
        create_proxy(
            "https://remote.test/mcp",
            allowed_hosts=("remote.test",),
            token_provider=_slow_token,
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(200, json={"jsonrpc": "2.0", "id": "1", "result": {"tools": []}})
            ),
        ),
    )
    await proxy.close()

    call_task = asyncio.create_task(slow_proxy.list_tools())
    await gate.wait()
    await slow_proxy.close()
    with pytest.raises(RuntimeError, match="closed"):
        await call_task
    assert created_clients == []

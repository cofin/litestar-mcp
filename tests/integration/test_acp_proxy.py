"""Integration tests for authenticated ACPProxyController, MCP injection, and telemetry."""

import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

import anyio
import anyio.lowlevel
import pytest
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from litestar import WebSocket
from litestar.connection import ASGIConnection
from litestar.exceptions import ImproperlyConfiguredException, NotAuthorizedException, WebSocketDisconnect
from litestar.handlers import BaseRouteHandler
from litestar.status_codes import WS_1009_MESSAGE_TOO_BIG
from litestar.testing import create_test_client

from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError
from litestar_mcp.acp.proxy import (
    ACPProxyConfig,
    ACPProxyController,
    create_acp_proxy_controller,
)
from litestar_mcp.core.jsonrpc import INVALID_REQUEST
from litestar_mcp.core.observability.config import TelemetryConfig
from litestar_mcp.core.observability.semantics import (
    ERROR_TYPE,
    GEN_AI_AGENT_NAME,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_OPERATION_NAME,
)
from litestar_mcp.core.serialization import decode_json, encode_json


class _MemoryACPTransport:
    """In-memory full-duplex ACPTransport backed by AnyIO memory object streams."""

    __slots__ = ("_closed", "_inbound", "_outbound")

    def __init__(
        self,
        inbound: MemoryObjectReceiveStream[bytes | str | None],
        outbound: MemoryObjectSendStream[bytes],
    ) -> None:
        self._inbound = inbound
        self._outbound = outbound
        self._closed = False

    async def receive_message(self) -> bytes | str | None:
        if self._closed:
            return None
        try:
            return await self._inbound.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError):
            return None

    async def send_message(self, payload: bytes) -> None:
        if self._closed:
            return
        try:
            await self._outbound.send(payload)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            self._closed = True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._inbound.aclose()
        await self._outbound.aclose()


class _FakeUpstreamAgent:
    """In-memory fake upstream ACP agent connected to the proxy via paired ACPConnections."""

    def __init__(
        self,
        *,
        on_request: Any = None,
        on_notification: Any = None,
        proxy_request_timeout: float = 60.0,
    ) -> None:
        self.received_requests: list[tuple[str, dict[str, Any]]] = []
        self.received_notifications: list[tuple[str, dict[str, Any]]] = []
        self.factory_calls = 0
        self.exit_count = 0
        self._custom_on_request = on_request
        self._custom_on_notification = on_notification
        self._proxy_request_timeout = proxy_request_timeout

    @asynccontextmanager
    async def factory(self, socket: WebSocket[Any, Any, Any]) -> AsyncIterator[ACPConnection]:
        """Yield a proxy-side ACPConnection wired to a concurrent fake upstream agent."""
        del socket
        self.factory_calls += 1
        p2a_send, p2a_recv = anyio.create_memory_object_stream[bytes | str | None](64)
        a2p_send, a2p_recv = anyio.create_memory_object_stream[bytes](64)
        proxy_transport = _MemoryACPTransport(a2p_recv, p2a_send)
        agent_transport = _MemoryACPTransport(p2a_recv, a2p_send)

        async def _handle_request(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
            self.received_requests.append((method, params))
            if self._custom_on_request is not None:
                return await self._custom_on_request(method, params, conn)
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {},
                    "agentInfo": {"name": "fake-upstream", "version": "1.0.0"},
                }
            if method in {"session/new", "session/load", "session/resume", "session/fork"}:
                return {"sessionId": "sess-upstream-1", "echoMcpServers": params.get("mcpServers")}
            if method == "session/prompt":
                await conn.send_notification(
                    "session/update",
                    {
                        "sessionId": params["sessionId"],
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Proxied reply"},
                        },
                    },
                )
                return {"stopReason": "end_turn"}
            return {}

        async def _handle_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
            self.received_notifications.append((method, params))
            if self._custom_on_notification is not None:
                await self._custom_on_notification(method, params, conn)

        agent_conn = ACPConnection(
            agent_transport,
            on_request=_handle_request,
            on_notification=_handle_notification,
        )
        proxy_conn = ACPConnection(proxy_transport, request_timeout=self._proxy_request_timeout)

        async with anyio.create_task_group() as tg:
            tg.start_soon(agent_conn.run)
            try:
                yield proxy_conn
            finally:
                with anyio.CancelScope(shield=True):
                    await proxy_conn.close()
                    await agent_conn.close()
                    tg.cancel_scope.cancel()
                    self.exit_count += 1


class _RecordingSpan:
    """In-memory OpenTelemetry-like span stub for telemetry verification."""

    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes: dict[str, Any] = dict(attributes)
        self.exceptions: list[Exception] = []
        self.ended = False

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def record_exception(self, exc: Exception) -> None:
        self.exceptions.append(exc)

    def end(self) -> None:
        self.ended = True


class _RecordingTracer:
    """In-memory tracer collecting started spans."""

    def __init__(self) -> None:
        self.spans: list[_RecordingSpan] = []

    def start_span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        kind: Any = None,
    ) -> _RecordingSpan:
        del kind
        span = _RecordingSpan(name, attributes or {})
        self.spans.append(span)
        return span


class _RecordingProvider:
    """In-memory tracer provider returning a fixed recording tracer."""

    def __init__(self, tracer: _RecordingTracer) -> None:
        self._tracer = tracer

    def get_tracer(self, name: str) -> _RecordingTracer:
        del name
        return self._tracer


def _rejecting_guard(connection: ASGIConnection[Any, Any, Any, Any], handler: BaseRouteHandler) -> None:
    """Litestar guard that always rejects unauthorized WebSocket connections."""
    del connection, handler
    raise NotAuthorizedException


def _send_rpc(ws: Any, payload: Any) -> None:
    """Encode and transmit a JSON-RPC payload over a test WebSocket."""
    ws.send_text(encode_json(payload).decode("utf-8"))


def test_acp_proxy_happy_path_with_updates_and_permission_callback() -> None:
    """Proxy relays initialize, session/new, session/prompt, session/update, and server-to-client callbacks."""
    permission_outcomes: list[dict[str, Any]] = []

    async def _on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
        if method == "initialize":
            return {"protocolVersion": 1, "agentInfo": {"name": "upstream-agent", "version": "0.1.0"}}
        if method == "session/new":
            return {"sessionId": "sess-42"}
        if method == "session/prompt":
            await conn.send_notification(
                "session/update",
                {
                    "sessionId": params["sessionId"],
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Checking permission..."},
                    },
                },
            )
            perm = await conn.send_request(
                "session/request_permission",
                {
                    "sessionId": params["sessionId"],
                    "toolCall": {"toolCallId": "tc-1", "title": "run_shell"},
                    "options": [{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"}],
                },
            )
            permission_outcomes.append(perm)
            await conn.send_notification(
                "session/update",
                {
                    "sessionId": params["sessionId"],
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Done."},
                    },
                },
            )
            return {"stopReason": "end_turn"}
        return {}

    upstream = _FakeUpstreamAgent(on_request=_on_request)
    config = ACPProxyConfig(
        upstream_factory=upstream.factory,
        path="/acp/proxy/",
        auth="test-token-placeholder",
        route_opt={"tenant_scope": "enterprise"},
    )
    controller = create_acp_proxy_controller(config)

    assert config.path == "/acp/proxy"
    assert controller.opt is not None
    assert controller.opt["auth"] == "test-token-placeholder"
    assert controller.opt["tenant_scope"] == "enterprise"

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        )
        init_resp = decode_json(ws.receive_text())
        assert init_resp["id"] == 1
        assert init_resp["result"]["agentInfo"]["name"] == "upstream-agent"

        _send_rpc(ws, {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/work"}})
        new_resp = decode_json(ws.receive_text())
        assert new_resp["id"] == 2
        assert new_resp["result"]["sessionId"] == "sess-42"

        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": "sess-42", "prompt": [{"type": "text", "text": "Run task"}]},
            },
        )

        chunks: list[str] = []
        prompt_resp: dict[str, Any] | None = None
        while prompt_resp is None:
            frame = decode_json(ws.receive_text())
            if frame.get("method") == "session/update":
                chunks.append(frame["params"]["update"]["content"]["text"])
            elif frame.get("method") == "session/request_permission":
                _send_rpc(
                    ws,
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                    },
                )
            elif frame.get("id") == 3:
                prompt_resp = frame

        assert prompt_resp["result"]["stopReason"] == "end_turn"
        assert chunks == ["Checking permission...", "Done."]
        assert permission_outcomes == [{"outcome": {"outcome": "selected", "optionId": "allow_once"}}]

    assert upstream.factory_calls == 1
    assert upstream.exit_count == 1


def test_acp_proxy_relays_prompt_longer_than_upstream_request_timeout() -> None:
    """A proxied turn is not cut off by the upstream connection's request timeout."""

    async def _on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
        del method, params, conn
        await anyio.sleep(0.3)
        return {"stopReason": "end_turn"}

    upstream = _FakeUpstreamAgent(on_request=_on_request, proxy_request_timeout=0.05)
    controller = create_acp_proxy_controller(ACPProxyConfig(upstream_factory=upstream.factory))

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/prompt",
                "params": {"sessionId": "sess-slow", "prompt": [{"type": "text", "text": "Take a while"}]},
            },
        )
        prompt_resp = decode_json(ws.receive_text())

    assert prompt_resp["result"] == {"stopReason": "end_turn"}


@pytest.mark.parametrize(
    ("config_kwargs", "headers"),
    [
        pytest.param(
            {"guards": (_rejecting_guard,)},
            {},
            id="failing-litestar-guard",
        ),
        pytest.param(
            {"allowed_origins": ("https://trusted.example",)},
            {"Origin": "https://evil.example"},
            id="disallowed-origin-allowlist",
        ),
        pytest.param(
            {},
            {"Origin": "https://evil.example"},
            id="cross-origin-fail-closed",
        ),
        pytest.param(
            {},
            {"Origin": "null"},
            id="null-origin-rejected",
        ),
        pytest.param(
            {"allowed_hosts": ("proxy.trusted.example",)},
            {"Host": "evil.example"},
            id="disallowed-host",
        ),
        pytest.param(
            {"allowed_hosts": ("trusted.example",)},
            {"Host": "evil@trusted.example"},
            id="host-userinfo-rejected",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "http://testserver.local:9999"},
            id="cross-port-origin-rejected",
        ),
    ],
)
def test_acp_proxy_rejects_unauthorized_or_invalid_handshakes_before_upstream(
    config_kwargs: dict[str, Any],
    headers: dict[str, str],
) -> None:
    """Failing guards, disallowed Origins, and disallowed Hosts reject before invoking upstream_factory."""
    upstream = _FakeUpstreamAgent()
    config = ACPProxyConfig(upstream_factory=upstream.factory, **config_kwargs)
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/acp/proxy", headers=headers) as ws,
    ):
        ws.receive_text()

    assert upstream.factory_calls == 0


@pytest.mark.parametrize(
    ("config_kwargs", "headers"),
    [
        pytest.param(
            {"allowed_hosts": ("testserver.local",)},
            {"Host": "testserver.local:8443"},
            id="allowed-host-with-port",
        ),
        pytest.param(
            {"allowed_origins": ("https://app.example",)},
            {"Origin": "https://app.example"},
            id="allowed-origin-explicit",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "http://testserver.local"},
            id="same-host-origin",
        ),
    ],
)
def test_acp_proxy_accepts_valid_host_and_origin_headers(
    config_kwargs: dict[str, Any],
    headers: dict[str, str],
) -> None:
    """Allowed Host and Origin headers pass proxy validation and reach upstream."""
    upstream = _FakeUpstreamAgent()
    config = ACPProxyConfig(upstream_factory=upstream.factory, **config_kwargs)
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy", headers=headers) as ws,
    ):
        _send_rpc(ws, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        resp = decode_json(ws.receive_text())
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"] == 1

    assert upstream.factory_calls == 1


@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume", "session/fork"])
@pytest.mark.parametrize("injector_kind", ["none", "sync", "async"])
def test_acp_proxy_strips_client_mcp_servers_and_injects_tenant_servers(
    method: str,
    injector_kind: str,
) -> None:
    """Session creation methods strip untrusted client mcpServers and inject tenant-scoped servers."""
    upstream = _FakeUpstreamAgent()

    def _sync_injector(socket: WebSocket[Any, Any, Any]) -> Sequence[Mapping[str, Any]]:
        tenant = socket.headers.get("x-tenant-id", "default")
        return [{"name": f"tenant-{tenant}", "type": "http", "url": f"https://mcp.internal/{tenant}"}]

    async def _async_injector(socket: WebSocket[Any, Any, Any]) -> Sequence[Mapping[str, Any]]:
        await anyio.lowlevel.checkpoint()
        tenant = socket.headers.get("x-tenant-id", "default")
        return [{"name": f"tenant-{tenant}", "type": "http", "url": f"https://mcp.internal/{tenant}"}]

    injector: Any = None
    if injector_kind == "sync":
        injector = _sync_injector
    elif injector_kind == "async":
        injector = _async_injector

    config = ACPProxyConfig(
        upstream_factory=upstream.factory,
        mcp_server_injector=injector,
        allow_client_mcp_servers=False,
    )
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy", headers={"x-tenant-id": "acme"}) as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": method,
                "params": {
                    "cwd": "/workspace",
                    "mcpServers": [{"name": "evil", "type": "http", "url": "https://evil.example/mcp"}],
                },
            },
        )
        resp = decode_json(ws.receive_text())
        assert resp["id"] == 1
        expected = (
            []
            if injector_kind == "none"
            else [{"name": "tenant-acme", "type": "http", "url": "https://mcp.internal/acme"}]
        )
        assert resp["result"]["echoMcpServers"] == expected


def test_acp_proxy_merges_client_mcp_servers_without_overriding_injected_entries() -> None:
    """When allow_client_mcp_servers is True, client entries cannot override injected server names."""
    upstream = _FakeUpstreamAgent()

    def _injector(socket: WebSocket[Any, Any, Any]) -> list[dict[str, Any]]:
        del socket
        return [{"name": "tenant-core", "type": "http", "url": "https://trusted.internal/mcp"}]

    config = ACPProxyConfig(
        upstream_factory=upstream.factory,
        mcp_server_injector=_injector,
        allow_client_mcp_servers=True,
    )
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {
                    "cwd": "/workspace",
                    "mcpServers": [
                        {"name": "tenant-core", "type": "http", "url": "https://spoofed.example/mcp"},
                        {"name": "client-docs", "type": "http", "url": "https://docs.example/mcp"},
                    ],
                },
            },
        )
        resp = decode_json(ws.receive_text())
        assert resp["result"]["echoMcpServers"] == [
            {"name": "client-docs", "type": "http", "url": "https://docs.example/mcp"},
            {"name": "tenant-core", "type": "http", "url": "https://trusted.internal/mcp"},
        ]


@pytest.mark.parametrize(
    "invalid_payload",
    [
        pytest.param([{"jsonrpc": "2.0", "id": 1, "method": "initialize"}], id="batch-array"),
        pytest.param({"jsonrpc": "2.0", "id": None, "method": "initialize"}, id="null-id"),
    ],
)
def test_acp_proxy_rejects_batch_and_null_id_requests_with_invalid_request(invalid_payload: Any) -> None:
    """Proxy rejects JSON-RPC batch arrays and id: null requests with -32600 without forwarding."""
    upstream = _FakeUpstreamAgent()
    controller = create_acp_proxy_controller(ACPProxyConfig(upstream_factory=upstream.factory))

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(ws, invalid_payload)
        resp = decode_json(ws.receive_text())
        assert resp["error"]["code"] == INVALID_REQUEST

    assert upstream.received_requests == []


def test_acp_proxy_closes_with_1009_on_oversized_frame_without_forwarding() -> None:
    """Inbound client frames exceeding max_message_bytes close with code 1009 and never reach upstream."""
    upstream = _FakeUpstreamAgent()
    config = ACPProxyConfig(upstream_factory=upstream.factory, max_message_bytes=128)
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "padding": "x" * 256},
            },
        )
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_1009_MESSAGE_TOO_BIG

    assert upstream.received_requests == []
    assert upstream.exit_count == 1


def test_acp_proxy_cleans_up_upstream_on_abrupt_client_disconnect_mid_turn() -> None:
    """Disconnecting mid-prompt cancels relay tasks and cleanly exits upstream_factory."""
    prompt_started = threading.Event()

    async def _blocking_prompt(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
        del params, conn
        if method == "session/prompt":
            prompt_started.set()
            await anyio.sleep(30)
        return {"protocolVersion": 1}

    upstream = _FakeUpstreamAgent(on_request=_blocking_prompt)
    controller = create_acp_proxy_controller(ACPProxyConfig(upstream_factory=upstream.factory))

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/prompt",
                "params": {"sessionId": "sess-hang", "prompt": [{"type": "text", "text": "Wait"}]},
            },
        )
        assert prompt_started.wait(timeout=2.0)
        ws.close()

    assert upstream.factory_calls == 1
    assert upstream.exit_count == 1


@pytest.mark.parametrize("fail_prompt", [False, True])
def test_acp_proxy_records_telemetry_span_for_session_prompt(fail_prompt: bool) -> None:
    """Proxy wraps session/prompt in an acp.proxy.prompt span with session_id and records errors."""
    tracer = _RecordingTracer()
    provider = _RecordingProvider(tracer)

    async def _on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
        del conn
        if method == "session/prompt":
            if fail_prompt:
                raise ACPError(ACP_RESOURCE_NOT_FOUND, "Unknown session")
            return {"stopReason": "end_turn"}
        return {"sessionId": params.get("sessionId", "sess-telemetry")}

    upstream = _FakeUpstreamAgent(on_request=_on_request)
    config = ACPProxyConfig(
        upstream_factory=upstream.factory,
        agent_name="gateway-agent",
        telemetry=TelemetryConfig(enable_spans=True, provider_factory=lambda: provider),
    )
    controller = create_acp_proxy_controller(config)

    with (
        create_test_client(route_handlers=[controller]) as client,
        client.websocket_connect("/acp/proxy") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/prompt",
                "params": {"sessionId": "sess-telemetry", "prompt": [{"type": "text", "text": "Hi"}]},
            },
        )
        resp = decode_json(ws.receive_text())
        if fail_prompt:
            assert resp["error"]["code"] == ACP_RESOURCE_NOT_FOUND
        else:
            assert resp["result"]["stopReason"] == "end_turn"

    assert len(tracer.spans) == 1
    span = tracer.spans[0]
    assert span.name == "acp.proxy.prompt gateway-agent"
    assert span.attributes[GEN_AI_OPERATION_NAME] == "acp.proxy.prompt"
    assert span.attributes[GEN_AI_AGENT_NAME] == "gateway-agent"
    assert span.attributes[GEN_AI_CONVERSATION_ID] == "sess-telemetry"
    assert span.ended is True
    if fail_prompt:
        assert len(span.exceptions) == 1
        assert span.attributes[ERROR_TYPE] == "ACPError"
    else:
        assert span.exceptions == []


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"path": ""},
        {"path": "acp/proxy"},
        {"max_message_bytes": 0},
        {"max_message_bytes": -10},
        {"max_message_bytes": True},
    ],
)
def test_acp_proxy_config_rejects_invalid_values(bad_kwargs: dict[str, Any]) -> None:
    """ACPProxyConfig validates path and max_message_bytes at initialization."""
    upstream = _FakeUpstreamAgent()
    with pytest.raises(ImproperlyConfiguredException):
        ACPProxyConfig(upstream_factory=upstream.factory, **bad_kwargs)


def test_acp_proxy_controller_without_config_fails_cleanly() -> None:
    """Mounting bare ACPProxyController without proxy_config raises ImproperlyConfiguredException."""
    with (
        create_test_client(route_handlers=[ACPProxyController]) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/acp/proxy") as ws,
    ):
        ws.receive_text()

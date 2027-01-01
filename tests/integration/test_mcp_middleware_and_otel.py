"""Integration tests for MCPConfig middleware, Store caching, SSE progress, and OpenTelemetry wiring."""

import logging
import sys
from typing import Any

import httpx2
import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency
from litestar.params import FromQuery
from litestar.stores.memory import MemoryStore
from litestar.stores.registry import StoreRegistry
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, Tool
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, JSONRPCRequest
from litestar_mcp.core.observability import (
    GEN_AI_TOOL_NAME,
    JSONRPC_ERROR_CODE,
    MCP_METHOD_NAME,
    MCP_PROTOCOL_VERSION,
    MCP_RESOURCE_URI,
    MCP_SESSION_ID,
    TelemetryConfig,
)
from litestar_mcp.core.serialization import from_json
from litestar_mcp.mcp.client import MCPStreamableHTTPClient, mcp_request_headers, prepare_mcp_request
from litestar_mcp.mcp.middleware import (
    LoggingMiddleware,
    RateLimitingMiddleware,
    ResponseCachingMiddleware,
    TelemetryMiddleware,
    TimingMiddleware,
)
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from tests.integration.conftest import rpc


class _RecordingSpan:
    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes = dict(attributes)
        self.ended = False
        self.exceptions: list[Exception] = []
        self.status: Any = None

    def end(self) -> None:
        self.ended = True

    def record_exception(self, exc: Exception) -> None:
        self.exceptions.append(exc)

    def set_status(self, status: Any) -> None:
        self.status = status

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


class _RecordingTracer:
    def __init__(self) -> None:
        self.spans: list[_RecordingSpan] = []

    def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _RecordingSpan:
        span = _RecordingSpan(name, attributes)
        self.spans.append(span)
        return span


class _RecordingProvider:
    def __init__(self) -> None:
        self.tracer = _RecordingTracer()

    def get_tracer(self, name: str) -> _RecordingTracer:
        return self.tracer


@pytest.mark.parametrize(
    ("kwargs", "match_pattern"),
    [
        ({"middleware": "bad"}, "middleware must be a sequence"),
        ({"middleware": b"bad"}, "middleware must be a sequence"),
        ({"middleware": 123}, "middleware must be a sequence"),
        ({"middleware": [123]}, "Every entry in middleware must be callable"),
        ({"telemetry": "bad"}, "telemetry must be a TelemetryConfig instance or None"),
        ({"telemetry": 123}, "telemetry must be a TelemetryConfig instance or None"),
    ],
)
def test_mcp_config_rejects_invalid_middleware_and_telemetry(
    kwargs: dict[str, Any],
    match_pattern: str,
) -> None:
    """MCPConfig.__post_init__ rejects invalid middleware sequences and telemetry objects."""
    with pytest.raises(TypeError, match=match_pattern):
        MCPConfig(**kwargs)


@pytest.mark.parametrize(
    "telemetry",
    [None, TelemetryConfig(enable_spans=False)],
)
def test_zero_middleware_and_disabled_telemetry_keeps_otel_lazy(telemetry: TelemetryConfig | None) -> None:
    """Default MCPConfig or disabled TelemetryConfig builds an empty JSONRPCRouter without loading middleware or OTel."""

    @get("/ping", mcp_tool="ping", sync_to_thread=False)
    def ping() -> dict[str, str]:
        return {"status": "ok"}

    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod in {"opentelemetry", "litestar_mcp.mcp.middleware", "litestar_mcp.mcp._middleware_policies"}
        or mod.startswith(("opentelemetry.", "litestar_mcp.mcp.middleware.", "litestar_mcp.mcp._middleware_policies."))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        plugin = LitestarMCP(MCPConfig(telemetry=telemetry))
        assert not any(name == "opentelemetry" or name.startswith("opentelemetry.") for name in sys.modules)
        assert "litestar_mcp.mcp.middleware" not in sys.modules

        app = Litestar(route_handlers=[ping], plugins=[plugin])
        with TestClient(app=app) as client:
            result = rpc(client, "tools/call", {"name": "ping", "arguments": {}})
            assert result["result"]["structuredContent"] == {"status": "ok"}
            assert app.state.mcp_router.middleware == ()
            assert "litestar_mcp.mcp.middleware" not in sys.modules
            assert "litestar_mcp.mcp._middleware_policies" not in sys.modules
            assert "opentelemetry.trace" not in sys.modules
    finally:
        sys.modules.update(saved_modules)


def test_middleware_pipeline_2026_stateless_and_caching_invalidation() -> None:
    """ResponseCachingMiddleware binds the app store, serves cache hits, and invalidates on registry mutations."""

    @get("/alpha", mcp_tool="alpha", sync_to_thread=False)
    def alpha() -> dict[str, str]:
        return {"tool": "alpha"}

    timings: list[tuple[str, float, Exception | None]] = []

    def record_timing(
        request: JSONRPCRequest,
        context: MCPRequestContext,
        duration: float,
        error: Exception | None,
    ) -> None:
        timings.append((request.method, duration, error))

    cache_store = MemoryStore()
    store_registry = StoreRegistry(stores={"litestar_mcp_cache": cache_store})
    caching_mw = ResponseCachingMiddleware(ttl_seconds=60)
    timing_mw = TimingMiddleware(on_timing=record_timing)

    plugin = LitestarMCP(MCPConfig(middleware=[caching_mw, timing_mw]))
    app = Litestar(route_handlers=[alpha], plugins=[plugin], stores=store_registry)

    with TestClient(app=app) as client:
        assert caching_mw._get_store() is cache_store

        first = rpc(client, "tools/list", msg_id=1)
        first_names = [entry["name"] for entry in first["result"]["tools"]]
        assert first_names == ["alpha"]
        assert len(timings) == 1

        second = rpc(client, "tools/list", msg_id=2)
        assert second["id"] == 2
        assert [entry["name"] for entry in second["result"]["tools"]] == ["alpha"]
        assert len(timings) == 1

        def beta() -> dict[str, str]:
            return {"tool": "beta"}

        plugin.register_tool(Tool(beta, name="beta", description="Dynamic beta tool"))

        third = rpc(client, "tools/list", msg_id=3)
        third_names = sorted(entry["name"] for entry in third["result"]["tools"])
        assert third_names == ["alpha", "beta"]
        assert len(timings) == 2


@pytest.mark.anyio
async def test_middleware_pipeline_2025_session_mode() -> None:
    """2025-11-25 sessions execute TimingMiddleware and TelemetryMiddleware with session and version span attributes."""

    @get("/echo", mcp_tool="echo", sync_to_thread=False)
    def echo(message: FromQuery[str]) -> dict[str, str]:
        return {"echo": message}

    provider = _RecordingProvider()
    timings: list[str] = []

    def record_timing(
        request: JSONRPCRequest,
        context: MCPRequestContext,
        duration: float,
        error: Exception | None,
    ) -> None:
        timings.append(request.method)

    config = MCPConfig(
        base_path="/rpc",
        middleware=[
            TimingMiddleware(on_timing=record_timing),
            TelemetryMiddleware(telemetry=TelemetryConfig(enable_spans=True, provider_factory=lambda: provider)),
        ],
    )
    app = Litestar(route_handlers=[echo], plugins=[LitestarMCP(config)])

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/rpc",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
        ) as client,
    ):
        init_result = await client.initialize()
        assert init_result["protocolVersion"] == "2025-11-25"
        session_id = client.session_id
        assert isinstance(session_id, str)
        assert len(session_id) > 0

        tool_output = await client.call_tool("echo", {"message": "hello"})
        assert tool_output == {"echo": "hello"}

    assert timings == ["initialize", "tools/call"]
    call_spans = [span for span in provider.tracer.spans if span.attributes.get(MCP_METHOD_NAME) == "tools/call"]
    assert len(call_spans) == 1
    call_span = call_spans[0]
    assert call_span.ended is True
    assert call_span.attributes[MCP_PROTOCOL_VERSION] == "2025-11-25"
    assert call_span.attributes[MCP_SESSION_ID] == session_id
    assert call_span.attributes[GEN_AI_TOOL_NAME] == "echo"


@pytest.mark.anyio
async def test_middleware_preserves_progress_sse_stream() -> None:
    """_progress_response streams progress events and final JSON-RPC result through active middleware."""
    handler_calls = 0

    @get("/progress-work", mcp_tool="progress_work")
    async def progress_work(mcp_context: NamedDependency[MCPRequestContext]) -> dict[str, Any]:
        nonlocal handler_calls
        handler_calls += 1
        await mcp_context.report_progress(1, total=2, message="step 1")
        await mcp_context.report_progress(2, total=2, message="step 2")
        return {"run": handler_calls}

    class _ListLogHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.INFO)
            self.messages: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.messages.append(record.getMessage())

    provider = _RecordingProvider()
    timings: list[str] = []
    middleware_logger = logging.getLogger("tests.integration.mcp_middleware_progress")
    middleware_logger.setLevel(logging.INFO)
    log_handler = _ListLogHandler()
    middleware_logger.addHandler(log_handler)

    def record_timing(
        request: JSONRPCRequest,
        context: MCPRequestContext,
        duration: float,
        error: Exception | None,
    ) -> None:
        timings.append(request.method)

    config = MCPConfig(
        telemetry=TelemetryConfig(enable_spans=True, provider_factory=lambda: provider),
        middleware=[
            TimingMiddleware(on_timing=record_timing),
            LoggingMiddleware(logger=middleware_logger, level=logging.INFO),
            ResponseCachingMiddleware(methods=("tools/call", "tools/list")),
        ],
    )
    app = Litestar(route_handlers=[progress_work], plugins=[LitestarMCP(config)])

    async def _invoke_progress(http_client: httpx2.AsyncClient, msg_id: int, token: str) -> list[dict[str, Any]]:
        raw_message = {
            "jsonrpc": "2.0",
            "id": msg_id,
            "method": "tools/call",
            "params": {
                "name": "progress_work",
                "arguments": {},
                "_meta": {"progressToken": token},
            },
        }
        payload = prepare_mcp_request(raw_message)
        headers = mcp_request_headers(payload)
        events: list[dict[str, Any]] = []
        async with http_client.stream("POST", "/mcp", json=payload, headers=headers) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    parsed = from_json(line.removeprefix("data:").strip())
                    assert isinstance(parsed, dict)
                    events.append(parsed)
        return events

    try:
        async with (
            app.lifespan(),
            httpx2.AsyncClient(
                transport=ASGIStreamingTransport(app), base_url="http://testserver.local"
            ) as http_client,
        ):
            first_events = await _invoke_progress(http_client, 10, "tok-a")
            second_events = await _invoke_progress(http_client, 11, "tok-b")
    finally:
        middleware_logger.removeHandler(log_handler)

    assert [event.get("method") for event in first_events[:-1]] == [
        "notifications/progress",
        "notifications/progress",
    ]
    assert first_events[0]["params"] == {"progressToken": "tok-a", "progress": 1, "total": 2, "message": "step 1"}
    assert first_events[1]["params"] == {"progressToken": "tok-a", "progress": 2, "total": 2, "message": "step 2"}
    assert first_events[-1]["id"] == 10
    assert first_events[-1]["result"]["structuredContent"] == {"run": 1}

    assert second_events[-1]["id"] == 11
    assert second_events[-1]["result"]["structuredContent"] == {"run": 2}
    assert handler_calls == 2
    assert timings == ["tools/call", "tools/call"]
    assert len(provider.tracer.spans) == 2
    assert all(span.ended for span in provider.tracer.spans)
    assert any("MCP request completed method=tools/call" in message for message in log_handler.messages)


def test_telemetry_config_auto_wires_otel_spans_and_rate_limit_error() -> None:
    """MCPConfig.telemetry auto-wires TelemetryMiddleware and records jsonrpc.error.code on 429 rate limits."""

    @get("/work", mcp_tool="work", sync_to_thread=False)
    def work() -> dict[str, bool]:
        return {"ok": True}

    provider = _RecordingProvider()
    clock_time = 50.0
    rate_limiter = RateLimitingMiddleware(rate=1.0, burst=1, clock=lambda: clock_time)
    config = MCPConfig(
        telemetry=TelemetryConfig(enable_spans=True, provider_factory=lambda: provider),
        middleware=[rate_limiter],
    )
    app = Litestar(route_handlers=[work], plugins=[LitestarMCP(config)])

    with TestClient(app=app) as client:
        ok_resp = rpc(client, "tools/call", {"name": "work", "arguments": {}}, msg_id=1)
        assert ok_resp["result"]["structuredContent"] == {"ok": True}

        limited_resp = rpc(client, "tools/call", {"name": "work", "arguments": {}}, msg_id=2)
        assert limited_resp["error"]["code"] == INTERNAL_ERROR
        assert limited_resp["error"]["data"]["statusCode"] == 429

        router_middlewares = app.state.mcp_router.middleware
        assert len(router_middlewares) == 2
        assert isinstance(router_middlewares[0], TelemetryMiddleware)
        assert router_middlewares[1] is rate_limiter

    assert len(provider.tracer.spans) == 2
    first_span, second_span = provider.tracer.spans
    assert first_span.ended is True
    assert first_span.attributes[GEN_AI_TOOL_NAME] == "work"
    assert JSONRPC_ERROR_CODE not in first_span.attributes

    assert second_span.ended is True
    assert second_span.attributes[GEN_AI_TOOL_NAME] == "work"
    assert second_span.attributes[JSONRPC_ERROR_CODE] == INTERNAL_ERROR


def test_telemetry_config_does_not_duplicate_explicit_telemetry_middleware() -> None:
    """Explicit TelemetryMiddleware in MCPConfig.middleware prevents inserting a duplicate wrapper."""

    @get("/noop", mcp_tool="noop", sync_to_thread=False)
    def noop() -> dict[str, bool]:
        return {"ok": True}

    provider = _RecordingProvider()
    telemetry_cfg = TelemetryConfig(enable_spans=True, provider_factory=lambda: provider)
    explicit_mw = TelemetryMiddleware(telemetry=telemetry_cfg)
    app = Litestar(
        route_handlers=[noop],
        plugins=[LitestarMCP(MCPConfig(telemetry=telemetry_cfg, middleware=[explicit_mw]))],
    )

    with TestClient(app=app) as client:
        resp = rpc(client, "tools/call", {"name": "noop", "arguments": {}})
        assert resp["result"]["structuredContent"] == {"ok": True}
        assert app.state.mcp_router.middleware == (explicit_mw,)

    assert len(provider.tracer.spans) == 1


@pytest.mark.parametrize("bad_name", [["x"], {"nested": 1}, 123, "   "])
def test_non_string_client_info_name_falls_back_to_anonymous(bad_name: Any) -> None:
    """Non-string or blank clientInfo.name values fall back to 'anonymous' on MCPRequestContext."""
    observed_client_ids: list[str] = []

    @get("/inspect", mcp_tool="inspect_ctx", sync_to_thread=False)
    def inspect_ctx(mcp_context: NamedDependency[MCPRequestContext]) -> dict[str, str]:
        observed_client_ids.append(mcp_context.client_id)
        return {"client_id": mcp_context.client_id}

    app = Litestar(route_handlers=[inspect_ctx], plugins=[LitestarMCP()])
    with TestClient(app=app) as client:
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "inspect_ctx",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientInfo": {"name": bad_name},
                    },
                },
            },
            headers={"MCP-Protocol-Version": "2026-07-28"},
        )
        assert resp.status_code == 200
        assert resp.json()["result"]["structuredContent"] == {"client_id": "anonymous"}

    assert observed_client_ids == ["anonymous"]


def test_http_rate_limiting_cannot_be_bypassed_by_rotating_client_info_name() -> None:
    """Rotating clientInfo.name across HTTP requests shares the same rate-limit bucket."""

    @get("/work-rl", mcp_tool="work_rl", sync_to_thread=False)
    def work_rl() -> dict[str, bool]:
        return {"ok": True}

    clock_time = 100.0
    rate_limiter = RateLimitingMiddleware(rate=1.0, burst=1, clock=lambda: clock_time)
    app = Litestar(route_handlers=[work_rl], plugins=[LitestarMCP(MCPConfig(middleware=[rate_limiter]))])

    with TestClient(app=app) as client:
        first = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "work_rl",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientInfo": {"name": "client-one"},
                    },
                },
            },
            headers={"MCP-Protocol-Version": "2026-07-28"},
        ).json()
        second = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "work_rl",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientInfo": {"name": "client-two"},
                    },
                },
            },
            headers={"MCP-Protocol-Version": "2026-07-28"},
        ).json()

    assert first["result"]["structuredContent"] == {"ok": True}
    assert second["error"]["code"] == INTERNAL_ERROR
    assert second["error"]["data"]["statusCode"] == 429


@pytest.mark.parametrize(("config_scope", "expected_timings"), [("private", 2), ("public", 1)])
def test_http_public_caching_middleware_respects_mcp_config_cache_scope(
    config_scope: Any,
    expected_timings: int,
) -> None:
    """Public ResponseCachingMiddleware respects MCPConfig.cache_scope='private' before _finalize_result."""

    @get("/item", mcp_tool="item", sync_to_thread=False)
    def item() -> dict[str, bool]:
        return {"ok": True}

    timings: list[str] = []
    caching_mw = ResponseCachingMiddleware(cache_scope="public", ttl_seconds=60)
    timing_mw = TimingMiddleware(on_timing=lambda req, _ctx, _dur, _err: timings.append(req.method))
    config = MCPConfig(cache_scope=config_scope, middleware=[caching_mw, timing_mw])
    app = Litestar(route_handlers=[item], plugins=[LitestarMCP(config)])

    with TestClient(app=app) as client:
        first = rpc(client, "tools/list", msg_id=1)
        second = rpc(client, "tools/list", msg_id=2)

    assert first["result"]["cacheScope"] == config_scope
    assert second["result"]["cacheScope"] == config_scope
    assert len(timings) == expected_timings


def test_http_telemetry_resources_read_omits_uri_from_span_name() -> None:
    """TelemetryMiddleware keeps resource URI on mcp.resource.uri attribute and omits it from span name."""

    @get("/secret-doc", mcp_resource="secret_doc", mcp_resource_uri="file:///private/doc.txt", sync_to_thread=False)
    def secret_doc() -> str:
        return "contents"

    provider = _RecordingProvider()
    config = MCPConfig(telemetry=TelemetryConfig(enable_spans=True, provider_factory=lambda: provider))
    app = Litestar(route_handlers=[secret_doc], plugins=[LitestarMCP(config)])

    with TestClient(app=app) as client:
        resp = rpc(client, "resources/read", {"uri": "file:///private/doc.txt"}, msg_id=1)
        assert resp["result"]["contents"][0]["text"] == "contents"

    assert len(provider.tracer.spans) == 1
    span = provider.tracer.spans[0]
    assert span.name == "resources/read"
    assert span.attributes[MCP_RESOURCE_URI] == "file:///private/doc.txt"
    assert span.ended is True

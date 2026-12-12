"""Unit tests for composable MCP JSON-RPC middleware classes."""

import asyncio
import logging
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

from litestar_mcp.core.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    DispatchNext,
    JSONRPCError,
    JSONRPCErrorException,
    JSONRPCMiddleware,
    JSONRPCRequest,
    JSONRPCRouter,
)
from litestar_mcp.core.observability import (
    ERROR_TYPE,
    GEN_AI_OPERATION_NAME,
    GEN_AI_TOOL_NAME,
    JSONRPC_ERROR_CODE,
    JSONRPC_PROTOCOL_VERSION,
    JSONRPC_REQUEST_ID,
    MCP_METHOD_NAME,
    MCP_PROMPT_NAME,
    MCP_PROTOCOL_VERSION,
    MCP_RESOURCE_URI,
    MCP_SESSION_ID,
    SpanManager,
    TelemetryConfig,
)
from litestar_mcp.mcp.middleware import (
    ErrorHandlingMiddleware,
    LoggingMiddleware,
    MCPMiddleware,
    TelemetryMiddleware,
    TimingMiddleware,
)
from litestar_mcp.mcp.service import MCPRequestContext

if TYPE_CHECKING:
    from collections.abc import Iterator


class _TrackingSpanManager(SpanManager):
    def __init__(self, telemetry: TelemetryConfig) -> None:
        super().__init__(telemetry)
        self.active_spans: list[Any] = []

    @contextmanager
    def use(self, span: Any) -> "Iterator[Any]":
        self.active_spans.append(span)
        try:
            with super().use(span):
                yield span
        finally:
            self.active_spans.pop()


class _RecordingSpan:
    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes = dict(attributes)
        self.end_count = 0
        self.exceptions: list[Exception] = []
        self.status: Any = None

    def end(self) -> None:
        self.end_count += 1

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


def _make_context(*, session_id: str | None = "sess-1", protocol_version: str = "2026-07-28") -> MCPRequestContext:
    return MCPRequestContext(
        client_id="client-1",
        owner_id="user-1",
        protocol_version=protocol_version,
        session_id=session_id,
    )


def test_mcp_middleware_satisfies_jsonrpc_protocol() -> None:
    """MCPMiddleware satisfies the runtime-checkable JSONRPCMiddleware protocol."""
    assert isinstance(MCPMiddleware(), JSONRPCMiddleware)


@pytest.mark.asyncio
async def test_mcp_middleware_subclass_intercepts_call_tool_only() -> None:
    """Overriding on_call_tool intercepts tools/call while passing tools/list straight through."""
    intercepted_methods: list[str] = []

    class ToolCallAuditMiddleware(MCPMiddleware):
        async def on_call_tool(
            self,
            request: JSONRPCRequest,
            context: MCPRequestContext,
            call_next: DispatchNext,
        ) -> dict[str, Any] | None:
            intercepted_methods.append(request.method)
            result = await call_next(request, context)
            if result is not None and "result" in result:
                result["result"]["audited"] = True
            return result

    async def handle_call(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"tool": params["name"]}

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"tools": ["greet"]}

    router = JSONRPCRouter(middleware=[ToolCallAuditMiddleware()])
    router.register("tools/call", handle_call)
    router.register("tools/list", handle_list)
    ctx = _make_context()

    call_resp = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call", params={"name": "greet"}),
        ctx,
    )
    list_resp = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"),
        ctx,
    )

    assert intercepted_methods == ["tools/call"]
    assert call_resp == {"jsonrpc": "2.0", "id": 1, "result": {"tool": "greet", "audited": True}}
    assert list_resp == {"jsonrpc": "2.0", "id": 2, "result": {"tools": ["greet"]}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "expected_hook"),
    [
        ("tools/call", "on_call_tool"),
        ("resources/read", "on_read_resource"),
        ("prompts/get", "on_get_prompt"),
        ("tools/list", "on_list_tools"),
        ("resources/list", "on_list_resources"),
        ("prompts/list", "on_list_prompts"),
        ("server/discover", "on_request"),
    ],
)
async def test_mcp_middleware_dispatches_all_method_hooks(method: str, expected_hook: str) -> None:
    """MCPMiddleware routes each MCP method through on_request and its matching method hook."""
    trace: list[str] = []

    class RecordingMiddleware(MCPMiddleware):
        async def on_request(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_request")
            return await call_next(request, context)

        async def on_call_tool(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_call_tool")
            return await call_next(request, context)

        async def on_read_resource(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_read_resource")
            return await call_next(request, context)

        async def on_get_prompt(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_get_prompt")
            return await call_next(request, context)

        async def on_list_tools(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_list_tools")
            return await call_next(request, context)

        async def on_list_resources(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_list_resources")
            return await call_next(request, context)

        async def on_list_prompts(self, request: JSONRPCRequest, context: MCPRequestContext, call_next: Any) -> Any:
            trace.append("on_list_prompts")
            return await call_next(request, context)

    async def handler(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"ok": True}

    router = JSONRPCRouter(middleware=[RecordingMiddleware()])
    router.register(method, handler)
    resp = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method=method), _make_context())

    assert resp == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    expected_trace = ["on_request"] if expected_hook == "on_request" else ["on_request", expected_hook]
    assert trace == expected_trace


@pytest.mark.asyncio
async def test_error_handling_middleware_maps_exceptions_in_insertion_order_and_calls_async_hook() -> None:
    """ErrorHandlingMiddleware matches error_map in insertion order and awaits async on_error."""
    observed: list[tuple[str, str]] = []

    async def on_error(exc: Exception, req: JSONRPCRequest, ctx: MCPRequestContext) -> None:
        observed.append((type(exc).__name__, req.method))

    async def fail_key_error(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        msg = "missing-key"
        raise KeyError(msg)

    middleware = ErrorHandlingMiddleware(
        error_map={
            KeyError: (-32001, "Missing item"),
            LookupError: (-32002, "Lookup failed"),
        },
        on_error=on_error,
    )
    router = JSONRPCRouter(middleware=[middleware])
    router.register("tools/call", fail_key_error)

    resp = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=7, method="tools/call"), _make_context())

    assert observed == [("KeyError", "tools/call")]
    assert resp == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {
            "code": -32001,
            "message": "Missing item",
            "data": {"error": "KeyError"},
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("include_traceback", [False, True])
async def test_error_handling_middleware_unmapped_traceback_policy(include_traceback: bool) -> None:
    """Unmapped exceptions hide tracebacks by default and include them only when enabled."""

    async def fail_runtime(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        msg = "db-password-secret"
        raise RuntimeError(msg)

    router = JSONRPCRouter(middleware=[ErrorHandlingMiddleware(include_traceback=include_traceback)])
    router.register("tools/call", fail_runtime)

    resp = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=9, method="tools/call"), _make_context())

    assert resp is not None
    error = resp["error"]
    assert error["code"] == INTERNAL_ERROR
    assert error["message"] == "Internal error"
    assert error["data"]["error"] == "RuntimeError"
    assert "db-password-secret" not in error["message"]
    if include_traceback:
        assert "traceback" in error["data"]
        assert "RuntimeError" in error["data"]["traceback"]
    else:
        assert error["data"] == {"error": "RuntimeError"}


@pytest.mark.asyncio
@pytest.mark.parametrize("handle_jsonrpc_errors", [False, True])
async def test_error_handling_middleware_jsonrpc_error_passthrough_and_hook(handle_jsonrpc_errors: bool) -> None:
    """JSONRPCErrorException passes through without on_error unless handle_jsonrpc_errors=True."""
    hook_calls: list[str] = []

    def on_error(exc: Exception, req: JSONRPCRequest, ctx: MCPRequestContext) -> None:
        hook_calls.append(type(exc).__name__)

    async def fail_params(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Invalid argument"))

    router = JSONRPCRouter(
        middleware=[ErrorHandlingMiddleware(on_error=on_error, handle_jsonrpc_errors=handle_jsonrpc_errors)]
    )
    router.register("tools/call", fail_params)

    resp = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/call"), _make_context())

    assert resp == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {"code": INVALID_PARAMS, "message": "Invalid argument"},
    }
    expected_hooks = ["JSONRPCErrorException"] if handle_jsonrpc_errors else []
    assert hook_calls == expected_hooks


@pytest.mark.asyncio
async def test_error_handling_middleware_does_not_catch_cancelled_error() -> None:
    """ErrorHandlingMiddleware never swallows asyncio.CancelledError."""
    hook_called = False

    def on_error(exc: Exception, req: JSONRPCRequest, ctx: MCPRequestContext) -> None:
        nonlocal hook_called
        hook_called = True

    async def cancel_handler(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        raise asyncio.CancelledError

    router = JSONRPCRouter(middleware=[ErrorHandlingMiddleware(on_error=on_error, handle_jsonrpc_errors=True)])
    router.register("tools/call", cancel_handler)

    with pytest.raises(asyncio.CancelledError):
        await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=4, method="tools/call"), _make_context())

    assert hook_called is False


@pytest.mark.asyncio
@pytest.mark.parametrize("should_fail", [False, True])
async def test_timing_middleware_records_duration_on_success_and_failure(
    should_fail: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TimingMiddleware reports non-negative duration on both success and failure and re-raises."""
    timings: list[tuple[str, float, Exception | None]] = []

    async def on_timing(req: JSONRPCRequest, ctx: MCPRequestContext, duration: float, exc: Exception | None) -> None:
        timings.append((req.method, duration, exc))

    async def handler(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        if should_fail:
            msg = "boom"
            raise ValueError(msg)
        return {"ok": True}

    logger = logging.getLogger("litestar_mcp.test.timing")
    mw = TimingMiddleware(on_timing=on_timing, logger=logger, log_level=logging.INFO)
    req = JSONRPCRequest(jsonrpc="2.0", id=10, method="tools/call")
    ctx = _make_context()

    async def call_next(r: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        return await handler(r.params, c)

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.timing"):
        if should_fail:
            with pytest.raises(ValueError, match="boom"):
                await mw(req, ctx, call_next)
        else:
            result = await mw(req, ctx, call_next)
            assert result == {"ok": True}

    assert len(timings) == 1
    method, duration, captured_exc = timings[0]
    assert method == "tools/call"
    assert duration >= 0.0
    if should_fail:
        assert isinstance(captured_exc, ValueError)
    else:
        assert captured_exc is None
    assert "tools/call" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("async_hook", [False, True])
@pytest.mark.parametrize("raise_jsonrpc", [False, True])
async def test_timing_middleware_hook_failure_never_masks_result_or_jsonrpc_error(
    async_hook: bool,
    raise_jsonrpc: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing on_timing callback logs a warning and never masks an RPC result or JSONRPCErrorException."""

    def sync_broken_hook(
        req: JSONRPCRequest,
        ctx: MCPRequestContext,
        duration: float,
        exc: Exception | None,
    ) -> None:
        msg = "metrics backend down"
        raise RuntimeError(msg)

    async def async_broken_hook(
        req: JSONRPCRequest,
        ctx: MCPRequestContext,
        duration: float,
        exc: Exception | None,
    ) -> None:
        msg = "async metrics backend down"
        raise RuntimeError(msg)

    logger = logging.getLogger("litestar_mcp.test.timing.hook_failure")
    mw = TimingMiddleware(
        on_timing=async_broken_hook if async_hook else sync_broken_hook,
        logger=logger,
        log_level=logging.INFO,
    )
    req = JSONRPCRequest(jsonrpc="2.0", id=21, method="tools/call")
    ctx = _make_context()

    async def call_next(r: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        if raise_jsonrpc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Bad input"))
        return {"jsonrpc": "2.0", "id": 21, "result": {"ok": True}}

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.timing.hook_failure"):
        if raise_jsonrpc:
            with pytest.raises(JSONRPCErrorException) as exc_info:
                await mw(req, ctx, call_next)
            assert exc_info.value.error.code == INVALID_PARAMS
        else:
            resp = await mw(req, ctx, call_next)
            assert resp == {"jsonrpc": "2.0", "id": 21, "result": {"ok": True}}

    assert "Timing callback failed" in caplog.text


@pytest.mark.asyncio
async def test_timing_middleware_tracks_cancellation_separately(caplog: pytest.LogCaptureFixture) -> None:
    """TimingMiddleware tracks CancelledError in logs without calling on_timing with error=None."""
    timings: list[tuple[str, float, Exception | None]] = []

    def on_timing(req: JSONRPCRequest, ctx: MCPRequestContext, duration: float, exc: Exception | None) -> None:
        timings.append((req.method, duration, exc))

    logger = logging.getLogger("litestar_mcp.test.timing.cancel")
    mw = TimingMiddleware(on_timing=on_timing, logger=logger, log_level=logging.INFO)
    req = JSONRPCRequest(jsonrpc="2.0", id=22, method="tools/call")
    ctx = _make_context()

    async def cancelled_next(r: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        raise asyncio.CancelledError

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.timing.cancel"), pytest.raises(asyncio.CancelledError):
        await mw(req, ctx, cancelled_next)

    assert timings == []
    assert "CancelledError" in caplog.text
    timing_records = [rec for rec in caplog.records if getattr(rec, "mcp_request_id", None) == 22]
    assert len(timing_records) == 1
    assert getattr(timing_records[0], "error", None) == "CancelledError"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_payloads", [False, True])
async def test_logging_middleware_payload_visibility_and_truncation(
    include_payloads: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LoggingMiddleware omits payloads by default and truncates them when include_payloads=True."""
    secret_param = "super-secret-value-" + ("x" * 100)
    secret_result = "response-payload-" + ("y" * 100)

    async def handler(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"output": secret_result}

    logger = logging.getLogger("litestar_mcp.test.logging")
    router = JSONRPCRouter(
        middleware=[
            LoggingMiddleware(
                logger=logger,
                level=logging.INFO,
                include_payloads=include_payloads,
                max_payload_length=24,
            )
        ]
    )
    router.register("tools/call", handler)

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.logging"):
        resp = await router.dispatch(
            JSONRPCRequest(jsonrpc="2.0", id=12, method="tools/call", params={"token": secret_param}),
            _make_context(session_id="sess-log"),
        )

    assert resp == {"jsonrpc": "2.0", "id": 12, "result": {"output": secret_result}}
    assert "tools/call" in caplog.text
    assert secret_param not in caplog.text
    assert secret_result not in caplog.text
    if include_payloads:
        assert "params=" in caplog.text
        assert "response=" in caplog.text
        assert "..." in caplog.text
        assert '{"token":"super-secre...' in caplog.text
        payload_records = [rec for rec in caplog.records if hasattr(rec, "mcp_params")]
        assert len(payload_records) == 1
        assert len(getattr(payload_records[0], "mcp_params", "")) <= 24
    else:
        assert "params=" not in caplog.text
        assert "response=" not in caplog.text


@pytest.mark.asyncio
async def test_logging_middleware_logs_failures_and_reraises(caplog: pytest.LogCaptureFixture) -> None:
    """LoggingMiddleware logs error class on failure and re-raises without leaking secrets."""

    async def failing(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        msg = "sensitive-internal-detail"
        raise RuntimeError(msg)

    logger = logging.getLogger("litestar_mcp.test.logging.error")
    mw = LoggingMiddleware(logger=logger, level=logging.INFO)

    async def call_next(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any] | None:
        return await failing(req.params, ctx)

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.logging.error"), pytest.raises(RuntimeError):
        await mw(
            JSONRPCRequest(jsonrpc="2.0", id=15, method="tools/call", params={"a": "b"}), _make_context(), call_next
        )

    assert "RuntimeError" in caplog.text
    assert "sensitive-internal-detail" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "expected_span_name", "expected_target_attrs"),
    [
        (
            "tools/call",
            {"name": "greet", "arguments": {"who": "world"}},
            "tools/call greet",
            {GEN_AI_TOOL_NAME: "greet", GEN_AI_OPERATION_NAME: "execute_tool"},
        ),
        (
            "resources/read",
            {"uri": "file:///docs/guide.md"},
            "resources/read",
            {MCP_RESOURCE_URI: "file:///docs/guide.md"},
        ),
        (
            "prompts/get",
            {"name": "summarize"},
            "prompts/get summarize",
            {MCP_PROMPT_NAME: "summarize"},
        ),
        (
            "tools/list",
            {},
            "tools/list",
            {},
        ),
    ],
)
async def test_telemetry_middleware_emits_mcp_and_jsonrpc_attributes(
    method: str,
    params: dict[str, Any],
    expected_span_name: str,
    expected_target_attrs: dict[str, Any],
) -> None:
    """TelemetryMiddleware emits expected span names, MCP attributes, and activates current span."""
    provider = _RecordingProvider()
    manager = _TrackingSpanManager(TelemetryConfig(enable_spans=True, provider_factory=lambda: provider))
    active_span_seen: list[Any] = []

    async def handler(p: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        active_span_seen.extend(manager.active_spans)
        return {"ok": True}

    router = JSONRPCRouter(middleware=[TelemetryMiddleware(span_manager=manager)])
    router.register(method, handler)

    resp = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id="req-42", method=method, params=params),
        _make_context(session_id="sess-otel", protocol_version="2026-07-28"),
    )

    assert resp == {"jsonrpc": "2.0", "id": "req-42", "result": {"ok": True}}
    assert len(provider.tracer.spans) == 1
    assert manager.active_spans == []
    span = provider.tracer.spans[0]
    assert span.name == expected_span_name
    assert span.end_count == 1
    assert active_span_seen == [span]
    assert span.attributes[MCP_METHOD_NAME] == method
    assert span.attributes[MCP_PROTOCOL_VERSION] == "2026-07-28"
    assert span.attributes[MCP_SESSION_ID] == "sess-otel"
    assert span.attributes[JSONRPC_PROTOCOL_VERSION] == "2.0"
    assert span.attributes[JSONRPC_REQUEST_ID] == "req-42"
    for key, val in expected_target_attrs.items():
        assert span.attributes[key] == val


@pytest.mark.asyncio
async def test_telemetry_middleware_records_jsonrpc_error_exception_and_generic_error() -> None:
    """TelemetryMiddleware records jsonrpc.error.code on JSONRPCErrorException and error.type on exceptions."""
    provider = _RecordingProvider()
    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=lambda: provider))
    mw = TelemetryMiddleware(span_manager=manager)
    ctx = _make_context()

    async def raise_jsonrpc(req: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Bad input"))

    async def raise_generic(req: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        msg = "unexpected failure"
        raise ValueError(msg)

    with pytest.raises(JSONRPCErrorException):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call", params={"name": "greet"}), ctx, raise_jsonrpc)

    with pytest.raises(ValueError, match="unexpected failure"):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call", params={"name": "greet"}), ctx, raise_generic)

    assert len(provider.tracer.spans) == 2
    rpc_span, err_span = provider.tracer.spans
    assert rpc_span.end_count == 1
    assert rpc_span.attributes[JSONRPC_ERROR_CODE] == INVALID_PARAMS
    assert rpc_span.attributes[ERROR_TYPE] == "JSONRPCErrorException"
    assert len(rpc_span.exceptions) == 1

    assert err_span.end_count == 1
    assert JSONRPC_ERROR_CODE not in err_span.attributes
    assert err_span.attributes[ERROR_TYPE] == "ValueError"
    assert len(err_span.exceptions) == 1


@pytest.mark.asyncio
async def test_telemetry_middleware_records_returned_error_dict_and_cancellation() -> None:
    """TelemetryMiddleware sets JSONRPC error attributes on returned error dicts and closes spans on cancellation."""
    provider = _RecordingProvider()
    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=lambda: provider))
    mw = TelemetryMiddleware(span_manager=manager)
    ctx = _make_context()

    async def return_error_dict(req: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        return {"jsonrpc": "2.0", "id": 1, "error": {"code": INVALID_PARAMS, "message": "Bad"}}

    async def cancel_next(req: JSONRPCRequest, c: MCPRequestContext) -> dict[str, Any] | None:
        raise asyncio.CancelledError

    resp = await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), ctx, return_error_dict)
    assert resp == {"jsonrpc": "2.0", "id": 1, "error": {"code": INVALID_PARAMS, "message": "Bad"}}

    with pytest.raises(asyncio.CancelledError):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call", params={"name": "greet"}), ctx, cancel_next)

    assert len(provider.tracer.spans) == 2
    dict_span, cancel_span = provider.tracer.spans
    from opentelemetry.trace import StatusCode

    assert dict_span.end_count == 1
    assert dict_span.attributes[JSONRPC_ERROR_CODE] == INVALID_PARAMS
    assert dict_span.attributes[ERROR_TYPE] == "JSONRPCError"
    assert dict_span.status is not None
    assert dict_span.status.status_code == StatusCode.ERROR

    assert cancel_span.end_count == 1
    assert cancel_span.exceptions == []


@pytest.mark.asyncio
async def test_telemetry_middleware_noop_when_spans_disabled() -> None:
    """TelemetryMiddleware is a clean no-op when enable_spans=False."""
    manager = SpanManager(TelemetryConfig(enable_spans=False))

    async def handler(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"tools": []}

    router = JSONRPCRouter(middleware=[TelemetryMiddleware(span_manager=manager)])
    router.register("tools/list", handler)

    resp = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), _make_context())
    assert resp == {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
    assert manager.is_enabled is False


@pytest.mark.asyncio
async def test_composed_middleware_pipeline_on_jsonrpc_router(caplog: pytest.LogCaptureFixture) -> None:
    """Telemetry, logging, timing, and error handling middleware compose cleanly on JSONRPCRouter."""
    provider = _RecordingProvider()
    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=lambda: provider))
    timings: list[tuple[str, float, Exception | None]] = []

    def on_timing(req: JSONRPCRequest, ctx: MCPRequestContext, duration: float, exc: Exception | None) -> None:
        timings.append((req.method, duration, exc))

    async def greet(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        if params.get("fail"):
            msg = "bad greet input"
            raise ValueError(msg)
        return {"greeting": f"hello {params.get('name', 'world')}"}

    logger = logging.getLogger("litestar_mcp.test.composed")
    router = JSONRPCRouter(
        middleware=[
            TelemetryMiddleware(span_manager=manager),
            LoggingMiddleware(logger=logger, level=logging.INFO),
            TimingMiddleware(on_timing=on_timing, logger=logger, log_level=logging.INFO),
            ErrorHandlingMiddleware(error_map={ValueError: (INVALID_PARAMS, "Invalid greet arguments")}),
        ]
    )
    router.register("tools/call", greet)
    ctx = _make_context(session_id="sess-composed")

    with caplog.at_level(logging.INFO, logger="litestar_mcp.test.composed"):
        ok_resp = await router.dispatch(
            JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call", params={"name": "greet", "fail": False}),
            ctx,
        )
        err_resp = await router.dispatch(
            JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call", params={"name": "greet", "fail": True}),
            ctx,
        )

    assert ok_resp == {"jsonrpc": "2.0", "id": 1, "result": {"greeting": "hello greet"}}
    assert err_resp == {
        "jsonrpc": "2.0",
        "id": 2,
        "error": {
            "code": INVALID_PARAMS,
            "message": "Invalid greet arguments",
            "data": {"error": "ValueError"},
        },
    }
    assert len(timings) == 2
    assert timings[0][2] is None
    assert isinstance(timings[1][2], JSONRPCErrorException)
    assert len(provider.tracer.spans) == 2
    assert provider.tracer.spans[0].end_count == 1
    assert provider.tracer.spans[1].end_count == 1
    assert provider.tracer.spans[1].attributes[JSONRPC_ERROR_CODE] == INVALID_PARAMS


def test_middleware_module_keeps_opentelemetry_lazy() -> None:
    """Importing litestar_mcp.mcp.middleware does not eagerly import opentelemetry."""
    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod == "opentelemetry" or mod.startswith(("opentelemetry.", "litestar_mcp.mcp.middleware"))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.mcp.middleware as mw_mod

        assert mw_mod.TelemetryMiddleware is not None
        assert "opentelemetry" not in sys.modules
    finally:
        for mod in list(sys.modules.keys()):
            if mod == "opentelemetry" or mod.startswith(("opentelemetry.", "litestar_mcp.mcp.middleware")):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.asyncio
async def test_telemetry_middleware_exposes_span_manager_for_public_reconfiguration() -> None:
    """TelemetryMiddleware.span_manager allows public tracer reconfiguration without private attribute access."""
    provider = _RecordingProvider()
    mw = TelemetryMiddleware(telemetry=TelemetryConfig(enable_spans=False))
    assert isinstance(mw.span_manager, SpanManager)
    initially_enabled = mw.span_manager.is_enabled
    assert initially_enabled is False

    mw.span_manager.configure_tracer(provider=provider)
    reconfigured_enabled = mw.span_manager.is_enabled
    assert reconfigured_enabled is True

    async def ok_next(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        del req, ctx
        return {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}

    resp = await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), _make_context(), ok_next)
    assert resp == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    assert len(provider.tracer.spans) == 1
    assert provider.tracer.spans[0].name == "tools/list"

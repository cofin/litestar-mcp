"""Composable JSON-RPC middleware classes for MCP dispatch pipelines."""

import importlib
import inspect
import logging
import time
import traceback
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from litestar.exceptions import SerializationException

from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.observability import ERROR_TYPE, JSONRPC_ERROR_CODE, SpanManager, TelemetryConfig
from litestar_mcp.core.serialization import to_json

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from litestar_mcp.core.jsonrpc import DispatchNext, JSONRPCRequest
    from litestar_mcp.mcp._middleware_policies import (
        DEFAULT_CACHEABLE_METHODS,
        DEFAULT_RETRYABLE_METHODS,
        MCP_CACHE_STORE_NAME,
        RateLimitingMiddleware,
        ResponseCachingMiddleware,
        RetryMiddleware,
    )
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "DEFAULT_CACHEABLE_METHODS",
    "DEFAULT_RETRYABLE_METHODS",
    "MCP_CACHE_STORE_NAME",
    "ErrorHandlingMiddleware",
    "LoggingMiddleware",
    "MCPMiddleware",
    "RateLimitingMiddleware",
    "ResponseCachingMiddleware",
    "RetryMiddleware",
    "TelemetryMiddleware",
    "TimingMiddleware",
)

_logger = logging.getLogger(__name__)

_ELLIPSIS = "..."

_METHOD_HOOKS: dict[str, str] = {
    "tools/call": "on_call_tool",
    "resources/read": "on_read_resource",
    "prompts/get": "on_get_prompt",
    "tools/list": "on_list_tools",
    "resources/list": "on_list_resources",
    "prompts/list": "on_list_prompts",
}


async def _maybe_await(result: "Awaitable[None] | None") -> "None":
    """Await a hook callback result when it returns an awaitable."""
    if inspect.isawaitable(result):
        await result


def _format_payload(payload: "Any", max_length: "int") -> "str":
    """Serialize and truncate a JSON-RPC payload for structured logging."""
    try:
        text = to_json(payload)
    except (SerializationException, TypeError, ValueError):
        text = repr(payload)
    if max_length <= 0:
        return ""
    if len(text) <= max_length:
        return text
    if max_length <= len(_ELLIPSIS):
        return text[:max_length]
    return f"{text[: max_length - len(_ELLIPSIS)]}{_ELLIPSIS}"


def _extract_mcp_targets(request: "JSONRPCRequest") -> "tuple[str | None, str | None, str | None]":
    """Extract tool, resource, or prompt identifiers from an MCP JSON-RPC request."""
    params = request.params if isinstance(request.params, Mapping) else {}
    tool_name: str | None = None
    resource_uri: str | None = None
    prompt_name: str | None = None
    if request.method == "tools/call":
        raw_name = params.get("name")
        if isinstance(raw_name, str) and raw_name:
            tool_name = raw_name
    elif request.method == "resources/read":
        raw_uri = params.get("uri")
        if isinstance(raw_uri, str) and raw_uri:
            resource_uri = raw_uri
    elif request.method == "prompts/get":
        raw_prompt = params.get("name")
        if isinstance(raw_prompt, str) and raw_prompt:
            prompt_name = raw_prompt
    return tool_name, resource_uri, prompt_name


class MCPMiddleware:
    """Base class for composable MCP JSON-RPC middleware with method-specific hooks."""

    async def __call__(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Route `request` through `on_request` and matching method-specific hooks."""
        hook_name = _METHOD_HOOKS.get(request.method)
        if hook_name is None:
            return await self.on_request(request, context, call_next)

        hook = cast(
            "Callable[[JSONRPCRequest, MCPRequestContext, DispatchNext], Awaitable[dict[str, Any] | None]]",
            getattr(self, hook_name),
        )

        async def _dispatch_to_hook(req: "JSONRPCRequest", ctx: "MCPRequestContext") -> "dict[str, Any] | None":
            return await hook(req, ctx, call_next)

        return await self.on_request(request, context, _dispatch_to_hook)

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept every MCP JSON-RPC request before method-specific hooks."""
        return await call_next(request, context)

    async def on_call_tool(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `tools/call` requests."""
        return await call_next(request, context)

    async def on_read_resource(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `resources/read` requests."""
        return await call_next(request, context)

    async def on_get_prompt(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `prompts/get` requests."""
        return await call_next(request, context)

    async def on_list_tools(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `tools/list` requests."""
        return await call_next(request, context)

    async def on_list_resources(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `resources/list` requests."""
        return await call_next(request, context)

    async def on_list_prompts(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept `prompts/list` requests."""
        return await call_next(request, context)


class ErrorHandlingMiddleware(MCPMiddleware):
    """Normalize unhandled exceptions into safe JSON-RPC errors with optional hooks."""

    def __init__(
        self,
        *,
        error_map: "Mapping[type[Exception], tuple[int, str]] | None" = None,
        on_error: "Callable[[Exception, JSONRPCRequest, MCPRequestContext], Awaitable[None] | None] | None" = None,
        include_traceback: "bool" = False,
        handle_jsonrpc_errors: "bool" = False,
    ) -> "None":
        """Initialize the error handling middleware.

        Args:
            error_map: Ordered mapping of exception types to `(code, message)` pairs.
            on_error: Optional sync or async callback invoked when an exception is handled.
            include_traceback: Include formatted traceback strings in `INTERNAL_ERROR` payloads.
            handle_jsonrpc_errors: Whether to invoke `on_error` and `error_map` for `JSONRPCErrorException`.
        """
        self._error_map: dict[type[Exception], tuple[int, str]] = dict(error_map) if error_map is not None else {}
        self._on_error = on_error
        self._include_traceback = include_traceback
        self._handle_jsonrpc_errors = handle_jsonrpc_errors

    def _map_error(self, exc: "Exception") -> "JSONRPCErrorException | None":
        for exc_type, (code, message) in self._error_map.items():
            if isinstance(exc, exc_type):
                return JSONRPCErrorException(
                    JSONRPCError(
                        code=code,
                        message=message,
                        data={"error": type(exc).__name__},
                    )
                )
        return None

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Execute `call_next` and convert unhandled exceptions into `JSONRPCErrorException`."""
        try:
            return await call_next(request, context)
        except JSONRPCErrorException as exc:
            if not self._handle_jsonrpc_errors:
                raise
            if self._on_error is not None:
                await _maybe_await(self._on_error(exc, request, context))
            mapped = self._map_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        except Exception as exc:
            if self._on_error is not None:
                await _maybe_await(self._on_error(exc, request, context))
            mapped = self._map_error(exc)
            if mapped is not None:
                raise mapped from exc
            data: dict[str, Any] = {"error": type(exc).__name__}
            if self._include_traceback:
                data["traceback"] = traceback.format_exc()
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INTERNAL_ERROR,
                    message="Internal error",
                    data=data,
                )
            ) from exc


class TimingMiddleware(MCPMiddleware):
    """Measure JSON-RPC dispatch duration using `time.perf_counter`."""

    def __init__(
        self,
        *,
        on_timing: "Callable[[JSONRPCRequest, MCPRequestContext, float, Exception | None], Awaitable[None] | None] | None" = None,
        logger: "logging.Logger | None" = None,
        log_level: "int" = logging.DEBUG,
    ) -> "None":
        """Initialize the timing middleware.

        Args:
            on_timing: Optional sync or async callback invoked with `(request, context, duration, error)`.
            logger: Optional stdlib logger receiving duration logs.
            log_level: Logging severity level used for timing entries.
        """
        self._on_timing = on_timing
        self._logger = logger or _logger
        self._log_level = log_level

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Measure elapsed dispatch time on both success and failure."""
        start = time.perf_counter()
        captured_exc: Exception | None = None
        captured_base_exc: BaseException | None = None
        try:
            return await call_next(request, context)
        except Exception as exc:
            captured_exc = exc
            raise
        except BaseException as exc:
            captured_base_exc = exc
            raise
        finally:
            elapsed = max(0.0, time.perf_counter() - start)
            error_obj: BaseException | None = captured_exc if captured_exc is not None else captured_base_exc
            if self._on_timing is not None and captured_base_exc is None:
                try:
                    await _maybe_await(self._on_timing(request, context, elapsed, captured_exc))
                except Exception:
                    self._logger.warning("Timing callback failed for MCP %s", request.method, exc_info=True)
            if self._logger.isEnabledFor(self._log_level):
                self._logger.log(
                    self._log_level,
                    "MCP %s completed in %.6fs%s",
                    request.method,
                    elapsed,
                    f" ({type(error_obj).__name__})" if error_obj is not None else "",
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "duration_seconds": elapsed,
                        "error": type(error_obj).__name__ if error_obj is not None else None,
                    },
                )


class LoggingMiddleware(MCPMiddleware):
    """Emit structured stdlib logs around MCP JSON-RPC dispatches."""

    def __init__(
        self,
        *,
        logger: "logging.Logger | None" = None,
        level: "int" = logging.INFO,
        include_payloads: "bool" = False,
        max_payload_length: "int" = 512,
    ) -> "None":
        """Initialize the logging middleware.

        Args:
            logger: Optional stdlib logger receiving structured lifecycle logs.
            level: Logging severity level for request start and completion entries.
            include_payloads: Whether to include truncated request parameters and response bodies.
            max_payload_length: Maximum character length for logged payload previews.
        """
        self._logger = logger or _logger
        self._level = level
        self._include_payloads = include_payloads
        self._max_payload_length = max_payload_length

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Log request start, completion, and failures without exposing payloads by default."""
        session_id = getattr(context, "session_id", None)
        start = time.perf_counter()
        if self._logger.isEnabledFor(self._level):
            if self._include_payloads:
                params_preview = _format_payload(request.params, self._max_payload_length)
                self._logger.log(
                    self._level,
                    "MCP request started method=%s id=%s session_id=%s params=%s",
                    request.method,
                    request.id,
                    session_id,
                    params_preview,
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "mcp_session_id": session_id,
                        "mcp_params": params_preview,
                    },
                )
            else:
                self._logger.log(
                    self._level,
                    "MCP request started method=%s id=%s session_id=%s",
                    request.method,
                    request.id,
                    session_id,
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "mcp_session_id": session_id,
                    },
                )
        try:
            response = await call_next(request, context)
        except Exception as exc:
            elapsed = max(0.0, time.perf_counter() - start)
            error_level = max(self._level, logging.ERROR)
            if self._logger.isEnabledFor(error_level):
                self._logger.log(
                    error_level,
                    "MCP request failed method=%s id=%s duration=%.6fs error=%s",
                    request.method,
                    request.id,
                    elapsed,
                    type(exc).__name__,
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "mcp_session_id": session_id,
                        "duration_seconds": elapsed,
                        "error": type(exc).__name__,
                    },
                )
            raise
        elapsed = max(0.0, time.perf_counter() - start)
        if self._logger.isEnabledFor(self._level):
            if self._include_payloads:
                response_preview = _format_payload(response, self._max_payload_length)
                self._logger.log(
                    self._level,
                    "MCP request completed method=%s id=%s duration=%.6fs response=%s",
                    request.method,
                    request.id,
                    elapsed,
                    response_preview,
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "mcp_session_id": session_id,
                        "duration_seconds": elapsed,
                        "mcp_response": response_preview,
                    },
                )
            else:
                self._logger.log(
                    self._level,
                    "MCP request completed method=%s id=%s duration=%.6fs",
                    request.method,
                    request.id,
                    elapsed,
                    extra={
                        "mcp_method": request.method,
                        "mcp_request_id": request.id,
                        "mcp_session_id": session_id,
                        "duration_seconds": elapsed,
                    },
                )
        return response


class TelemetryMiddleware(MCPMiddleware):
    """Wrap MCP JSON-RPC dispatches in OpenTelemetry spans using `SpanManager`."""

    def __init__(
        self,
        *,
        span_manager: "SpanManager | None" = None,
        telemetry: "TelemetryConfig | None" = None,
    ) -> "None":
        """Initialize the telemetry middleware.

        Args:
            span_manager: Optional pre-configured `SpanManager`.
            telemetry: Optional `TelemetryConfig` used when `span_manager` is not provided.
        """
        resolved_config = telemetry if telemetry is not None else TelemetryConfig(enable_spans=True)
        self._span_manager = span_manager if span_manager is not None else SpanManager(resolved_config)

    @property
    def span_manager(self) -> "SpanManager":
        """Return the `SpanManager` used to emit MCP OpenTelemetry spans."""
        return self._span_manager

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Start an OpenTelemetry MCP span, activate context, and record errors."""
        tool_name, resource_uri, prompt_name = _extract_mcp_targets(request)
        protocol_version = getattr(context, "protocol_version", None)
        session_id = getattr(context, "session_id", None)
        request_id: str | int | None
        if isinstance(request.id, (str, int)) and not isinstance(request.id, bool):
            request_id = request.id
        elif request.id is not None:
            request_id = str(request.id)
        else:
            request_id = None

        span = self._span_manager.start_mcp_span(
            request.method,
            protocol_version=protocol_version if isinstance(protocol_version, str) else None,
            session_id=session_id if isinstance(session_id, str) else None,
            request_id=request_id,
            tool_name=tool_name,
            resource_uri=resource_uri,
            prompt_name=prompt_name,
        )
        span_closed = False
        try:
            with self._span_manager.use(span):
                response = await call_next(request, context)
                if span is not None and isinstance(response, dict) and response.get("error") is not None:
                    error_obj = response.get("error")
                    error_description = ""
                    if isinstance(error_obj, Mapping):
                        error_code = error_obj.get("code")
                        if (
                            isinstance(error_code, int)
                            and not isinstance(error_code, bool)
                            and hasattr(span, "set_attribute")
                        ):
                            span.set_attribute(JSONRPC_ERROR_CODE, error_code)
                        raw_message = error_obj.get("message")
                        if isinstance(raw_message, str):
                            error_description = raw_message
                    if hasattr(span, "set_attribute"):
                        span.set_attribute(ERROR_TYPE, "JSONRPCError")
                    self._span_manager.record_error(span, error_description)
                return response
        except JSONRPCErrorException as exc:
            if span is not None and hasattr(span, "set_attribute"):
                span.set_attribute(JSONRPC_ERROR_CODE, exc.error.code)
            span_closed = True
            self._span_manager.end_span(span, error=exc)
            raise
        except Exception as exc:
            span_closed = True
            self._span_manager.end_span(span, error=exc)
            raise
        finally:
            if not span_closed:
                self._span_manager.end_span(span)


_POLICY_EXPORTS = frozenset(
    {
        "DEFAULT_CACHEABLE_METHODS",
        "DEFAULT_RETRYABLE_METHODS",
        "MCP_CACHE_STORE_NAME",
        "RateLimitingMiddleware",
        "ResponseCachingMiddleware",
        "RetryMiddleware",
    }
)


def __getattr__(name: "str") -> "Any":
    """Lazily resolve operational policy middleware symbols from `_middleware_policies`."""
    if name in _POLICY_EXPORTS:
        module = importlib.import_module("litestar_mcp.mcp._middleware_policies")
        value = getattr(module, name)
        globals()[name] = value
        return value
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> "list[str]":
    """Return module attributes including re-exported policy middleware symbols."""
    return sorted({*globals(), *__all__})

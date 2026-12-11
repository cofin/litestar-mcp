"""Lazy OpenTelemetry SpanManager implementation with zero-overhead no-op fallback."""

import logging
from contextlib import contextmanager, suppress
from importlib import import_module
from typing import TYPE_CHECKING, Any

from litestar_mcp.core.observability.config import TelemetryConfig
from litestar_mcp.core.observability.semantics import (
    ERROR_TYPE,
    GEN_AI_AGENT_NAME,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_OPERATION_NAME,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    JSONRPC_PROTOCOL_VERSION,
    JSONRPC_REQUEST_ID,
    LITESTAR_MCP_AGENT_GROUP,
    LITESTAR_MCP_TURN_ID,
    MCP_METHOD_NAME,
    MCP_PROMPT_NAME,
    MCP_PROTOCOL_VERSION,
    MCP_RESOURCE_URI,
    MCP_SESSION_ID,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_logger = logging.getLogger("litestar_mcp.observability")


class SpanManager:
    """Lazy OpenTelemetry span manager with graceful degradation.

    Provides zero-overhead no-op execution when OpenTelemetry is not installed
    or when spans are disabled.
    """

    __slots__ = (
        "_enabled",
        "_provider_factory",
        "_resource_attributes",
        "_span_kind",
        "_status_cls",
        "_status_code_cls",
        "_trace_api",
        "_tracer",
        "_tracer_name",
    )

    def __init__(self, telemetry: "TelemetryConfig | None" = None) -> None:
        """Initialize the SpanManager with configuration and resolve trace API if enabled."""
        telemetry = telemetry or TelemetryConfig()
        self._enabled = bool(telemetry.enable_spans)
        self._provider_factory = telemetry.provider_factory
        self._resource_attributes = dict(telemetry.resource_attributes or {})
        self._tracer_name = telemetry.tracer_name
        self._trace_api: Any | None = None
        self._status_cls: Any | None = None
        self._status_code_cls: Any | None = None
        self._span_kind: Any | None = None
        self._tracer: Any | None = None
        if self._enabled:
            self._resolve_api()

    @property
    def is_enabled(self) -> bool:
        """Return True once OpenTelemetry spans are available and active."""
        return bool(self._enabled and self._tracer)

    def start_agent_span(
        self,
        agent_name: str = "",
        action: str = "invoke_agent",
        *,
        agent_group: str | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> Any:
        """Start a span representing an agent turn with standard GenAI semantic conventions."""
        if not self._enabled:
            return None
        attrs: dict[str, Any] = dict(self._resource_attributes)
        attrs[GEN_AI_OPERATION_NAME] = action
        attrs[GEN_AI_AGENT_NAME] = agent_name
        if session_id:
            attrs[GEN_AI_CONVERSATION_ID] = session_id
        if turn_id:
            attrs[LITESTAR_MCP_TURN_ID] = turn_id
        if agent_group:
            attrs[LITESTAR_MCP_AGENT_GROUP] = agent_group
        if model:
            attrs[GEN_AI_REQUEST_MODEL] = model
        if provider:
            attrs[GEN_AI_PROVIDER_NAME] = provider
        if attributes:
            attrs.update(attributes)
        span_name = f"{action} {agent_name}".strip()
        return self._start_span(span_name, attrs)

    def start_tool_span(
        self,
        tool_name: str = "",
        call_id: str | None = None,
        *,
        attributes: dict[str, Any] | None = None,
    ) -> Any:
        """Start a span representing a single tool execution."""
        if not self._enabled:
            return None
        attrs: dict[str, Any] = dict(self._resource_attributes)
        attrs[GEN_AI_OPERATION_NAME] = "execute_tool"
        attrs[GEN_AI_TOOL_NAME] = tool_name
        if call_id:
            attrs[GEN_AI_TOOL_CALL_ID] = call_id
        if attributes:
            attrs.update(attributes)
        span_name = f"execute_tool {tool_name}".strip()
        return self._start_span(span_name, attrs)

    def start_mcp_span(
        self,
        method: str,
        *,
        protocol_version: str | None = None,
        session_id: str | None = None,
        request_id: str | int | None = None,
        tool_name: str | None = None,
        resource_uri: str | None = None,
        prompt_name: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> Any:
        """Start an OpenTelemetry span for an MCP JSON-RPC operation."""
        if not self._enabled:
            return None
        attrs: dict[str, Any] = dict(self._resource_attributes)
        attrs[MCP_METHOD_NAME] = method
        attrs[JSONRPC_PROTOCOL_VERSION] = "2.0"
        if protocol_version:
            attrs[MCP_PROTOCOL_VERSION] = protocol_version
        if session_id:
            attrs[MCP_SESSION_ID] = session_id
        if request_id is not None:
            attrs[JSONRPC_REQUEST_ID] = str(request_id)
        if tool_name:
            attrs[GEN_AI_TOOL_NAME] = tool_name
            attrs[GEN_AI_OPERATION_NAME] = "execute_tool"
        if resource_uri:
            attrs[MCP_RESOURCE_URI] = resource_uri
        if prompt_name:
            attrs[MCP_PROMPT_NAME] = prompt_name
        if attributes:
            attrs.update(attributes)
        target = tool_name or prompt_name
        span_name = f"{method} {target}".strip() if target else method
        return self._start_span(span_name, attrs)

    def set_usage(self, span: Any, prompt_tokens: int, completion_tokens: int) -> None:
        """Record input and output token usage on an agent turn span."""
        if span is None:
            return
        with suppress(Exception):
            if hasattr(span, "set_attribute"):
                span.set_attribute(GEN_AI_USAGE_INPUT_TOKENS, prompt_tokens)
                span.set_attribute(GEN_AI_USAGE_OUTPUT_TOKENS, completion_tokens)

    def start_span(self, name: str, attributes: dict[str, Any] | None = None) -> Any:
        """Start a generic span with custom attributes."""
        if not self._enabled:
            return None
        merged = dict(self._resource_attributes)
        if attributes:
            merged.update(attributes)
        return self._start_span(name, merged)

    def record_error(self, span: Any, description: str = "") -> None:
        """Mark an active span with OpenTelemetry ERROR status without closing it."""
        if span is None:
            return
        with suppress(Exception):
            if self._status_cls and self._status_code_cls and hasattr(span, "set_status"):
                status = self._status_cls(self._status_code_cls.ERROR, description)
                span.set_status(status)

    def end_span(self, span: Any, error: Exception | None = None) -> None:
        """Close a span and record errors when provided."""
        if span is None:
            return
        try:
            with suppress(Exception):
                if error:
                    if hasattr(span, "record_exception"):
                        span.record_exception(error)
                    if hasattr(span, "set_attribute"):
                        span.set_attribute(ERROR_TYPE, type(error).__name__)
                    self.record_error(span, str(error))
        finally:
            with suppress(Exception):
                span.end()

    @contextmanager
    def span(self, name: str, attributes: dict[str, Any] | None = None) -> "Iterator[Any]":
        """Context manager for tracing blocks with automatic end and error capture."""
        s = self.start_span(name, attributes)
        captured_error: Exception | None = None
        try:
            yield s
        except Exception as exc:
            captured_error = exc
            raise
        finally:
            self.end_span(s, error=captured_error)

    @contextmanager
    def use(self, span: Any) -> "Iterator[Any]":
        """Make span current in the OpenTelemetry context during execution."""
        if span is None or self._trace_api is None or not hasattr(self._trace_api, "use_span"):
            yield span
            return
        with self._trace_api.use_span(span, end_on_exit=False):
            yield span

    def _start_span(self, name: str, attributes: dict[str, Any]) -> Any:
        tracer = self._get_tracer()
        if tracer is None:
            return None
        span_kind = self._span_kind
        if span_kind is None:
            return tracer.start_span(name=name, attributes=attributes)
        return tracer.start_span(name=name, attributes=attributes, kind=span_kind)

    def _get_tracer(self) -> Any:
        if not self._enabled:
            return None
        if self._tracer is None:
            self._resolve_api()
        return self._tracer

    def _resolve_api(self) -> None:
        provider = None
        if self._provider_factory is not None:
            with suppress(Exception):
                provider = self._provider_factory()

        try:
            trace = import_module("opentelemetry.trace")
            status_module = import_module("opentelemetry.trace.status")
        except ImportError:
            if provider is not None and hasattr(provider, "get_tracer"):
                self._tracer = provider.get_tracer(self._tracer_name)
                return
            _logger.debug("OpenTelemetry import failed - disabling spans")
            self._enabled = False
            self._tracer = None
            return

        span_kind_cls = trace.SpanKind
        status_cls = status_module.Status
        status_code_cls = status_module.StatusCode

        if provider is not None and hasattr(provider, "get_tracer"):
            self._tracer = provider.get_tracer(self._tracer_name)
        else:
            self._tracer = trace.get_tracer(self._tracer_name)

        self._trace_api = trace
        self._status_cls = status_cls
        self._status_code_cls = status_code_cls
        self._span_kind = span_kind_cls.INTERNAL


__all__ = ("SpanManager",)

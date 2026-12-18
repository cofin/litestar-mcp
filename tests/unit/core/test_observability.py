"""Unit tests for OpenTelemetry observability and SpanManager."""

import asyncio
from typing import Any

import pytest

from litestar_mcp.core import observability
from litestar_mcp.core.observability import (
    JSONRPC_PROTOCOL_VERSION,
    JSONRPC_REQUEST_ID,
    MCP_METHOD_NAME,
    MCP_PROMPT_NAME,
    MCP_PROTOCOL_VERSION,
    MCP_RESOURCE_URI,
    MCP_SESSION_ID,
    SpanManager,
    TelemetryConfig,
    semantics,
)
from litestar_mcp.core.observability import _spans as spans_mod
from litestar_mcp.core.observability.semantics import (
    GEN_AI_AGENT_NAME,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_OPERATION_NAME,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    LITESTAR_MCP_AGENT_GROUP,
    LITESTAR_MCP_TURN_ID,
)


class _MockSpan:
    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes = dict(attributes)
        self.ended = False
        self.exceptions: list[Exception] = []

    def end(self) -> None:
        self.ended = True

    def record_exception(self, exc: Exception) -> None:
        self.exceptions.append(exc)

    def set_status(self, status: Any) -> None:
        pass

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


class _MockTracer:
    def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
        return _MockSpan(name, attributes)


class _MockProvider:
    def get_tracer(self, name: str) -> _MockTracer:
        return _MockTracer()


def test_span_manager_disabled_by_default() -> None:
    """SpanManager is disabled by default matching sqlspec convention."""
    config = TelemetryConfig()
    assert not config.enable_spans
    manager = SpanManager(config)
    assert not manager.is_enabled

    span = manager.start_span("test.span")
    assert span is None

    agent_span = manager.start_agent_span(agent_name="tester")
    assert agent_span is None

    tool_span = manager.start_tool_span(tool_name="adder")
    assert tool_span is None

    manager.end_span(span)

    with manager.span("context.span") as s:
        assert s is None

    with manager.use(span) as active:
        assert active is None


def test_span_manager_enabled_with_mock_tracer() -> None:
    """SpanManager populates GenAI semantic convention attributes."""

    class MockSpan:
        def __init__(self, name: str, attributes: dict[str, Any]) -> None:
            self.name = name
            self.attributes = dict(attributes)
            self.ended = False
            self.exceptions: list[Exception] = []

        def end(self) -> None:
            self.ended = True

        def record_exception(self, exc: Exception) -> None:
            self.exceptions.append(exc)

        def set_status(self, status: Any) -> None:
            pass

        def set_attribute(self, key: str, value: Any) -> None:
            self.attributes[key] = value

    class MockTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> MockSpan:
            return MockSpan(name, attributes)

    class MockProvider:
        def get_tracer(self, name: str) -> MockTracer:
            return MockTracer()

    config = TelemetryConfig(
        enable_spans=True,
        provider_factory=MockProvider,
        resource_attributes={"service.name": "litestar-mcp-test"},
    )
    manager = SpanManager(config)
    assert manager.is_enabled

    agent_span = manager.start_agent_span(
        agent_name="analyst",
        agent_group="research",
        session_id="sess-123",
        turn_id="turn-456",
        model="gemini-4-hydrogen",
    )
    assert agent_span is not None
    assert agent_span.name == "invoke_agent analyst"
    assert agent_span.attributes[GEN_AI_OPERATION_NAME] == "invoke_agent"
    assert agent_span.attributes[GEN_AI_AGENT_NAME] == "analyst"
    assert agent_span.attributes[LITESTAR_MCP_AGENT_GROUP] == "research"
    assert agent_span.attributes[GEN_AI_CONVERSATION_ID] == "sess-123"
    assert agent_span.attributes[LITESTAR_MCP_TURN_ID] == "turn-456"
    assert agent_span.attributes[GEN_AI_REQUEST_MODEL] == "gemini-4-hydrogen"
    assert agent_span.attributes["service.name"] == "litestar-mcp-test"

    manager.set_usage(agent_span, prompt_tokens=100, completion_tokens=25)
    assert agent_span.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 100
    assert agent_span.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 25

    manager.end_span(agent_span)
    assert agent_span.ended

    tool_span = manager.start_tool_span(
        tool_name="calculator",
        call_id="call-1",
    )
    assert tool_span is not None
    assert tool_span.name == "execute_tool calculator"
    assert tool_span.attributes[GEN_AI_OPERATION_NAME] == "execute_tool"
    assert tool_span.attributes[GEN_AI_TOOL_NAME] == "calculator"
    assert tool_span.attributes[GEN_AI_TOOL_CALL_ID] == "call-1"
    manager.end_span(tool_span)
    assert tool_span.ended


@pytest.mark.parametrize(
    ("name", "expected_value"),
    [
        ("MCP_METHOD_NAME", "mcp.method.name"),
        ("MCP_PROTOCOL_VERSION", "mcp.protocol.version"),
        ("MCP_SESSION_ID", "mcp.session.id"),
        ("MCP_RESOURCE_URI", "mcp.resource.uri"),
        ("MCP_PROMPT_NAME", "mcp.prompt.name"),
        ("JSONRPC_PROTOCOL_VERSION", "jsonrpc.protocol.version"),
        ("JSONRPC_REQUEST_ID", "jsonrpc.request.id"),
        ("JSONRPC_ERROR_CODE", "jsonrpc.error.code"),
    ],
)
def test_mcp_and_jsonrpc_semantic_constants_exported(name: str, expected_value: str) -> None:
    """All eight MCP and JSON-RPC semantic constants are exported in semantics and observability."""
    assert name in semantics.__all__
    assert name in observability.__all__
    assert getattr(semantics, name) == expected_value
    assert getattr(observability, name) == expected_value


def test_start_mcp_span_noop_when_disabled() -> None:
    """SpanManager.start_mcp_span returns None when spans are disabled."""
    manager = SpanManager(TelemetryConfig())
    assert manager.start_mcp_span("tools/call", tool_name="x") is None


@pytest.mark.parametrize(
    ("method", "kwargs", "expected_name", "expected_attrs"),
    [
        (
            "tools/call",
            {"tool_name": "calculator", "request_id": 0},
            "tools/call calculator",
            {
                "service.name": "litestar-mcp-test",
                MCP_METHOD_NAME: "tools/call",
                JSONRPC_PROTOCOL_VERSION: "2.0",
                JSONRPC_REQUEST_ID: "0",
                GEN_AI_TOOL_NAME: "calculator",
                GEN_AI_OPERATION_NAME: "execute_tool",
            },
        ),
        (
            "resources/read",
            {"resource_uri": "file:///docs/readme.md", "session_id": "sess-abc"},
            "resources/read",
            {
                "service.name": "litestar-mcp-test",
                MCP_METHOD_NAME: "resources/read",
                JSONRPC_PROTOCOL_VERSION: "2.0",
                MCP_RESOURCE_URI: "file:///docs/readme.md",
                MCP_SESSION_ID: "sess-abc",
            },
        ),
        (
            "prompts/get",
            {"prompt_name": "summarize"},
            "prompts/get summarize",
            {
                "service.name": "litestar-mcp-test",
                MCP_METHOD_NAME: "prompts/get",
                JSONRPC_PROTOCOL_VERSION: "2.0",
                MCP_PROMPT_NAME: "summarize",
            },
        ),
        (
            "tools/list",
            {"protocol_version": "2026-07-28", "attributes": {"custom.flag": True}},
            "tools/list",
            {
                "service.name": "litestar-mcp-test",
                MCP_METHOD_NAME: "tools/list",
                JSONRPC_PROTOCOL_VERSION: "2.0",
                MCP_PROTOCOL_VERSION: "2026-07-28",
                "custom.flag": True,
            },
        ),
    ],
)
def test_start_mcp_span_populates_mcp_and_jsonrpc_attributes(
    method: str,
    kwargs: dict[str, Any],
    expected_name: str,
    expected_attrs: dict[str, Any],
) -> None:
    """SpanManager.start_mcp_span populates MCP and JSON-RPC semantic attributes."""
    config = TelemetryConfig(
        enable_spans=True,
        provider_factory=_MockProvider,
        resource_attributes={"service.name": "litestar-mcp-test"},
    )
    manager = SpanManager(config)
    span = manager.start_mcp_span(method, **kwargs)
    assert span is not None
    assert span.name == expected_name
    assert span.attributes == expected_attrs
    manager.end_span(span)
    assert span.ended


def test_start_mcp_span_omits_high_cardinality_resource_uri_from_span_name() -> None:
    """SpanManager.start_mcp_span omits resource_uri from span_name while retaining mcp.resource.uri."""
    recorded: list[_MockSpan] = []

    class RecordingTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
            span = _MockSpan(name, attributes)
            recorded.append(span)
            return span

    class RecordingProvider:
        def get_tracer(self, name: str) -> RecordingTracer:
            return RecordingTracer()

    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=RecordingProvider))
    sensitive_uri = "file:///users/alice/secrets.json?token=xyz"
    span = manager.start_mcp_span("resources/read", resource_uri=sensitive_uri)

    assert span is not None
    assert len(recorded) == 1
    assert recorded[0].name == "resources/read"
    assert sensitive_uri not in recorded[0].name
    assert recorded[0].attributes[MCP_RESOURCE_URI] == sensitive_uri
    manager.end_span(span)


def test_span_context_manager_closes_span_on_cancelled_error() -> None:
    """SpanManager.span closes the active span in a finally block on asyncio.CancelledError."""
    recorded: list[_MockSpan] = []

    class RecordingTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
            span = _MockSpan(name, attributes)
            recorded.append(span)
            return span

    class RecordingProvider:
        def get_tracer(self, name: str) -> RecordingTracer:
            return RecordingTracer()

    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=RecordingProvider))

    def _cancel() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError), manager.span("work.item"):
        _cancel()

    assert len(recorded) == 1
    assert recorded[0].ended is True
    assert recorded[0].exceptions == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tracer": _MockTracer(), "provider": _MockProvider()},
        {"tracer": _MockTracer(), "provider_factory": _MockProvider},
        {"provider": _MockProvider(), "provider_factory": _MockProvider},
        {"tracer": _MockTracer(), "provider": _MockProvider(), "provider_factory": _MockProvider},
    ],
)
def test_span_manager_configure_tracer_rejects_multiple_sources(kwargs: dict[str, Any]) -> None:
    """SpanManager.configure_tracer rejects supplying more than one tracer source."""
    manager = SpanManager()
    with pytest.raises(ValueError, match="at most one"):
        manager.configure_tracer(**kwargs)


@pytest.mark.parametrize("bad_name", ["", "   ", 123])
def test_span_manager_configure_tracer_rejects_invalid_tracer_name(bad_name: Any) -> None:
    """SpanManager.configure_tracer rejects empty or non-string tracer names."""
    manager = SpanManager()
    with pytest.raises(ValueError, match="tracer_name"):
        manager.configure_tracer(tracer_name=bad_name)


def test_span_manager_configure_tracer_direct_injection_and_toggle() -> None:
    """SpanManager.configure_tracer injects a tracer directly and toggles emission cleanly."""
    recorded: list[_MockSpan] = []

    class RecordingTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
            span = _MockSpan(name, attributes)
            recorded.append(span)
            return span

    manager = SpanManager()
    initially_enabled = manager.is_enabled
    assert initially_enabled is False

    manager.configure_tracer(RecordingTracer())
    enabled_after_inject = manager.is_enabled
    assert enabled_after_inject is True
    first = manager.start_span("first")
    assert first is not None
    manager.end_span(first)

    manager.configure_tracer(enabled=False)
    enabled_after_disable = manager.is_enabled
    assert enabled_after_disable is False
    assert manager.start_span("disabled") is None

    manager.configure_tracer(enabled=True)
    enabled_after_reenable = manager.is_enabled
    assert enabled_after_reenable is True
    second = manager.start_span("second")
    assert second is not None
    manager.end_span(second)

    assert [s.name for s in recorded] == ["first", "second"]


def test_span_manager_configure_tracer_provider_and_tracer_name() -> None:
    """SpanManager.configure_tracer replaces providers and passes updated tracer_name."""
    seen_names: list[str] = []
    recorded: list[_MockSpan] = []

    class NamedProvider:
        def __init__(self, label: str) -> None:
            self.label = label

        def get_tracer(self, tracer_name: str) -> Any:
            seen_names.append(f"{self.label}:{tracer_name}")

            class NamedTracer:
                def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
                    span = _MockSpan(f"{tracer_name}:{name}", attributes)
                    recorded.append(span)
                    return span

            return NamedTracer()

    manager = SpanManager()
    manager.configure_tracer(provider=NamedProvider("p1"))
    assert manager.start_span("op1") is not None

    manager.configure_tracer(provider=NamedProvider("p2"), tracer_name="custom.scope")
    assert manager.start_span("op2") is not None

    manager.configure_tracer(tracer_name="renamed.scope")
    assert manager.start_span("op3") is not None

    assert seen_names == ["p1:litestar_mcp", "p2:custom.scope", "p2:renamed.scope"]
    assert [s.name for s in recorded] == ["litestar_mcp:op1", "custom.scope:op2", "renamed.scope:op3"]


def test_span_manager_configure_tracer_refreshes_global_tracer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parameterless configure_tracer re-resolves opentelemetry.trace.get_tracer after monkeypatching."""
    opentelemetry_trace = pytest.importorskip("opentelemetry.trace")
    recorded: list[_MockSpan] = []

    class PatchedTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
            span = _MockSpan(name, attributes)
            recorded.append(span)
            return span

    manager = SpanManager(TelemetryConfig(enable_spans=True))
    monkeypatch.setattr(opentelemetry_trace, "get_tracer", lambda _name: PatchedTracer())

    manager.configure_tracer()
    span = manager.start_span("refreshed.span")
    assert span is not None
    manager.end_span(span)
    assert [s.name for s in recorded] == ["refreshed.span"]


def test_span_manager_dynamic_provider_factory_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    """SpanManager dynamically tracks provider_factory transitions including None, swaps, and errors."""
    recorded: list[tuple[str, str]] = []

    class TaggedProvider:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def get_tracer(self, tracer_name: str) -> Any:
            del tracer_name
            tag = self.tag

            class TaggedTracer:
                def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
                    recorded.append((tag, name))
                    return _MockSpan(name, attributes)

            return TaggedTracer()

    monkeypatch.setattr(spans_mod, "import_module", lambda name: (_ for _ in ()).throw(ImportError(name)))

    current: dict[str, Any] = {"provider": None, "fail": False}

    def factory() -> Any:
        if current["fail"]:
            msg = "factory exploded"
            raise RuntimeError(msg)
        return current["provider"]

    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=factory))
    enabled_initial = manager.is_enabled
    assert enabled_initial is False
    assert manager.start_span("before") is None

    p1 = TaggedProvider("p1")
    current["provider"] = p1
    enabled_with_p1 = manager.is_enabled
    assert enabled_with_p1 is True
    assert manager.start_span("first") is not None

    p2 = TaggedProvider("p2")
    current["provider"] = p2
    assert manager.start_span("second") is not None

    current["fail"] = True
    enabled_on_fail = manager.is_enabled
    assert enabled_on_fail is False
    assert manager.start_span("errored") is None

    current["fail"] = False
    current["provider"] = None
    enabled_after_clear = manager.is_enabled
    assert enabled_after_clear is False
    assert manager.start_span("after") is None

    assert recorded == [("p1", "first"), ("p2", "second")]


def test_span_manager_disabled_never_imports_otel_or_calls_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disabled SpanManager stays no-op across is_enabled, start_span, and parameterless configure_tracer."""
    calls: list[str] = []

    def fail_import(name: str) -> Any:
        calls.append(f"import:{name}")
        raise AssertionError(name)

    def fail_factory() -> Any:
        calls.append("factory")
        raise AssertionError

    monkeypatch.setattr(spans_mod, "import_module", fail_import)
    manager = SpanManager(TelemetryConfig(enable_spans=False, provider_factory=fail_factory))

    assert manager.is_enabled is False
    assert manager.start_span("noop") is None
    manager.configure_tracer()
    assert manager.is_enabled is False
    assert calls == []


def test_span_manager_configure_tracer_repolls_provider_factory_and_resets_to_global(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Updating tracer_name/enabled re-polls provider_factory, and parameterless reset restores global OTel tracer."""
    opentelemetry_trace = pytest.importorskip("opentelemetry.trace")
    recorded: list[tuple[str, str]] = []

    class TaggedProvider:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def get_tracer(self, tracer_name: str) -> Any:
            tag = self.tag

            class TaggedTracer:
                def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
                    recorded.append((f"{tag}:{tracer_name}", name))
                    return _MockSpan(name, attributes)

            return TaggedTracer()

    class GlobalTracer:
        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _MockSpan:
            recorded.append(("global", name))
            return _MockSpan(name, attributes)

    monkeypatch.setattr(opentelemetry_trace, "get_tracer", lambda _name: GlobalTracer())

    current: dict[str, Any] = {"provider": TaggedProvider("p1")}
    manager = SpanManager(TelemetryConfig(enable_spans=True, provider_factory=lambda: current["provider"]))
    assert manager.start_span("one") is not None

    current["provider"] = TaggedProvider("p2")
    manager.configure_tracer(tracer_name="scope.two")
    assert manager.start_span("two") is not None

    manager.configure_tracer(enabled=False)
    current["provider"] = TaggedProvider("p3")
    manager.configure_tracer(enabled=True)
    assert manager.start_span("three") is not None

    current["provider"] = None
    assert manager.start_span("fallback") is not None

    current["provider"] = TaggedProvider("p4")
    manager.configure_tracer()
    assert manager.start_span("after_reset") is not None

    assert recorded == [
        ("p1:litestar_mcp", "one"),
        ("p2:scope.two", "two"),
        ("p3:scope.two", "three"),
        ("global", "fallback"),
        ("global", "after_reset"),
    ]

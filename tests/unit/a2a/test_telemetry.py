"""Unit tests for A2A request tracing."""

import sys
from typing import Any

import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

pytest.importorskip("a2a", reason="requires litestar-mcp[a2a]")

from a2a.plugins import manager as plugin_manager
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, Message, Part, Role
from a2a.utils import telemetry as legacy_telemetry

from a2a import plugins as a2a_plugins
from litestar_mcp.a2a import A2AConfig, LitestarA2A, build_a2a_plugins
from litestar_mcp.a2a.telemetry import traces_a2a_requests
from litestar_mcp.agent.bridges import acp_to_a2a, agent_to_a2a
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.observability import TelemetryConfig

_SEND_1_0 = (
    "/a2a",
    {"A2A-Version": "1.0"},
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {"message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
    },
)
_STREAM_1_0 = (_SEND_1_0[0], _SEND_1_0[1], {**_SEND_1_0[2], "method": "SendStreamingMessage"})
_SEND_0_3 = (
    "/a2a/v1/message:send",
    {"A2A-Version": "0.3"},
    {"message": {"messageId": "m-1", "role": "ROLE_USER", "content": [{"text": "hello"}]}},
)


class _EchoExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        reply = Message(message_id="reply", role=Role.ROLE_AGENT, parts=[Part(text=context.get_user_input())])
        await event_queue.enqueue_event(reply)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError


class _NoopPlugin(a2a_plugins.ServerPlugin):
    name = "noop"


def _card() -> AgentCard:
    return AgentCard(
        name="Echo",
        description="Echo agent",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(url="https://example.com/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
    )


def _tracing(**options: Any) -> tuple[TelemetryConfig, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return TelemetryConfig(enable_spans=True, provider_factory=lambda: provider, **options), exporter


async def _send(plugin: LitestarA2A, call: tuple[str, dict[str, str], dict[str, Any]] = _SEND_1_0) -> None:
    path, headers, body = call
    async with AsyncTestClient(app=Litestar(plugins=[plugin])) as client:
        response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 200
    assert "hello" in response.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("call", "version"),
    [(_SEND_1_0, "1.0"), (_STREAM_1_0, "1.0"), (_SEND_0_3, "0.3")],
    ids=["1.0-unary", "1.0-stream", "0.3-rest"],
)
async def test_requests_are_traced_with_the_configured_provider(
    call: tuple[str, dict[str, str], dict[str, Any]], version: str
) -> None:
    """Each request reports one span with the configured tracer name and attributes."""
    telemetry, exporter = _tracing(tracer_name="my-agent", resource_attributes={"deployment.environment": "test"})
    await _send(LitestarA2A(_card(), _EchoExecutor(), A2AConfig(telemetry=telemetry)), call)

    (span,) = exporter.get_finished_spans()
    assert span.instrumentation_scope is not None
    assert span.instrumentation_scope.name == "my-agent"
    assert span.attributes is not None
    assert span.attributes["deployment.environment"] == "test"
    assert version in span.attributes.values()


@pytest.mark.anyio
@pytest.mark.parametrize("telemetry", [None, TelemetryConfig()])
async def test_tracing_is_off_by_default(telemetry: TelemetryConfig | None) -> None:
    """No plugins are added unless spans are enabled."""
    assert build_a2a_plugins(telemetry) is None
    await _send(LitestarA2A(_card(), _EchoExecutor(), A2AConfig(telemetry=telemetry)))


@pytest.mark.anyio
async def test_missing_opentelemetry_leaves_the_agent_running(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without OpenTelemetry, enabling spans logs a warning and requests still work."""
    telemetry, exporter = _tracing()
    monkeypatch.setitem(sys.modules, "a2a.plugins.otel", None)
    await _send(LitestarA2A(_card(), _EchoExecutor(), A2AConfig(telemetry=telemetry)))
    assert "OpenTelemetry is not installed" in caplog.text
    assert not exporter.get_finished_spans()


@pytest.mark.anyio
async def test_global_plugins_keep_running_and_are_not_duplicated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tracing is added to the global plugins, unless they already trace requests."""
    telemetry, exporter = _tracing()
    noop = _NoopPlugin()
    monkeypatch.setattr(plugin_manager, "_global_manager", a2a_plugins.sequential(noop))
    manager: Any = build_a2a_plugins(telemetry)
    assert manager is not None
    assert manager.plugins[0].plugins == (noop,)

    monkeypatch.setattr(plugin_manager, "_global_manager", manager)
    assert build_a2a_plugins(telemetry) is None
    await _send(LitestarA2A(_card(), _EchoExecutor(), A2AConfig(telemetry=telemetry)))
    assert len(exporter.get_finished_spans()) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("traced", [True, False])
async def test_custom_handler_takes_the_plugins_directly(
    traced: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler that the app creates is traced only when it receives the plugins.

    Without them, the SDK's older tracing stays on so the handler keeps its spans.
    """
    telemetry, exporter = _tracing()
    monkeypatch.setattr(legacy_telemetry, "otel_enabled", True)
    card = _card()
    handler = DefaultRequestHandler(
        agent_executor=_EchoExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        plugins=build_a2a_plugins(telemetry) if traced else None,
    )
    await _send(LitestarA2A(card, handler, A2AConfig(telemetry=telemetry)))
    assert len(exporter.get_finished_spans()) == int(traced)
    assert ("plugins=build_a2a_plugins(telemetry)" in caplog.text) is not traced
    assert legacy_telemetry.otel_enabled is not traced


@pytest.mark.anyio
async def test_agent_to_a2a_traces_requests() -> None:
    """`agent_to_a2a` accepts the same tracing configuration."""
    telemetry, exporter = _tracing()
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="hello back")]])
    agent = Agent(name="echo", description="Echo agent", model=model)
    await _send(agent_to_a2a(agent, base_url="https://example.com", telemetry=telemetry))
    assert len(exporter.get_finished_spans()) == 1


def test_acp_to_a2a_traces_requests() -> None:
    """`acp_to_a2a` passes the tracing plugins to its request handler."""
    telemetry, _ = _tracing()
    client: Any = object()
    options: dict[str, Any] = {"name": "acp", "description": "ACP agent", "base_url": "https://example.com"}
    traced: Any = acp_to_a2a(client, **options, telemetry=telemetry).request_handler
    untraced: Any = acp_to_a2a(client, **options).request_handler
    assert traces_a2a_requests(traced.plugins)
    assert not traces_a2a_requests(untraced.plugins)


@pytest.mark.anyio
async def test_an_active_http_server_span_is_reused() -> None:
    """The SDK names an existing HTTP server span instead of starting a second one."""
    telemetry, exporter = _tracing()
    provider: Any = telemetry.provider_factory() if telemetry.provider_factory is not None else None
    tracer = provider.get_tracer("http")
    attributes = {"http.request.method": "POST"}

    def with_http_span(app: Any) -> Any:
        async def handle(scope: Any, receive: Any, send: Any) -> None:
            with tracer.start_as_current_span("POST /a2a", kind=SpanKind.SERVER, attributes=attributes):
                await app(scope, receive, send)

        return handle

    path, headers, body = _SEND_1_0
    plugin = LitestarA2A(_card(), _EchoExecutor(), A2AConfig(telemetry=telemetry))
    async with AsyncTestClient(app=Litestar(plugins=[plugin], middleware=[with_http_span])) as client:
        assert (await client.post(path, headers=headers, json=body)).status_code == 200

    names = [span.name for span in exporter.get_finished_spans()]
    assert len(names) == 1
    assert names[0] != "POST /a2a"


def test_config_rejects_other_telemetry_types() -> None:
    """A wrong telemetry type fails when the config is created."""
    with pytest.raises(TypeError, match="TelemetryConfig"):
        A2AConfig(telemetry=True)  # type: ignore[arg-type]

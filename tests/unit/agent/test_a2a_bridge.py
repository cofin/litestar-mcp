"""Unit tests for A2A protocol bridge."""

import importlib
import sys
from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Any, cast

import anyio
import httpx2
import pytest
from litestar import Litestar, get

pytest.importorskip("a2a")

from a2a.client import ClientConfig, ClientFactory
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    Message,
    Part,
    Role,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)

from litestar_mcp.a2a import (
    BoundedInMemoryTaskStore,
    FileUriPolicy,
    FileUriPolicyError,
    LitestarA2A,
)
from litestar_mcp.agent.bridges import a2a_to_tools, agent_to_a2a
from litestar_mcp.agent.models import GenerationOptions, MockModelClient, ModelCapabilities, ModelDelta
from litestar_mcp.agent.spec import Agent, AgentMessage
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.tools import Tool
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError

if TYPE_CHECKING:
    from a2a.server.request_handlers import DefaultRequestHandler


class _RecordingEventQueue(EventQueue):
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def enqueue_event(self, event: Event) -> None:
        self.events.append(event)


class _ErroringModelClient:
    def __init__(self, *, should_fail: bool = True) -> None:
        self._should_fail = should_fail

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[ModelDelta]:
        del system_instruction, messages, tools, options
        if self._should_fail:
            msg = "upstream model error"
            raise RuntimeError(msg)
        yield ModelDelta(event_type="delta", text="")


class _SlowCancelModelClient:
    def __init__(self) -> None:
        self.started = anyio.Event()
        self.released = anyio.Event()

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[ModelDelta]:
        del system_instruction, messages, tools, options
        self.started.set()
        await anyio.sleep(5)
        self.released.set()
        yield ModelDelta(event_type="delta", text="unreachable")


def _make_request_context(prompt: str, *, task_id: str = "t-123", context_id: str = "ctx-456") -> RequestContext:
    ctx = RequestContext(
        call_context=ServerCallContext(),
        task_id=task_id,
        context_id=context_id,
    )
    setattr(ctx, "get_user_input", lambda: prompt)
    return ctx


def test_agent_to_a2a_requires_base_url() -> None:
    """agent_to_a2a requires explicit base_url parameter."""
    agent = Agent(name="test_agent")
    with pytest.raises(TypeError):
        cast("Any", agent_to_a2a)(agent)


def test_agent_to_a2a_creates_plugin_with_safety_defaults() -> None:
    """agent_to_a2a wires BoundedInMemoryTaskStore, FileUriPolicy, and lazy exports."""
    import litestar_mcp.a2a as a2a_pkg
    import litestar_mcp.agent.bridges as bridges_pkg

    assert BoundedInMemoryTaskStore is a2a_pkg.BoundedInMemoryTaskStore
    assert FileUriPolicy is a2a_pkg.FileUriPolicy
    assert FileUriPolicyError is a2a_pkg.FileUriPolicyError
    assert "a2a_to_tools" in bridges_pkg.__all__
    assert callable(bridges_pkg.a2a_to_tools)

    policy = FileUriPolicy(allowed_hosts=("cdn.example.com",))
    agent = Agent(name="assistant", description="Assistant agent")
    plugin = agent_to_a2a(
        agent,
        path="/a2a",
        base_url="https://api.example.com",
        file_uri_policy=policy,
        max_tasks=64,
        task_ttl_seconds=120.0,
    )
    assert isinstance(plugin, LitestarA2A)
    assert plugin.agent_card.name == "assistant"
    assert plugin.agent_card.capabilities.streaming is True
    assert plugin.config.path == "/a2a"
    assert plugin.config.file_uri_policy is policy
    assert plugin.config.max_tasks == 64
    assert plugin.config.task_ttl_seconds == 120.0
    handler = cast("DefaultRequestHandler", plugin.request_handler)
    assert isinstance(handler.task_store, BoundedInMemoryTaskStore)


def test_agent_to_a2a_missing_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing the A2A bridge raises MissingDependencyError when the a2a SDK is unavailable."""
    monkeypatch.delitem(sys.modules, "litestar_mcp.agent.bridges.a2a", raising=False)
    monkeypatch.setitem(sys.modules, "a2a.client", None)

    with pytest.raises(MissingDependencyError, match="a2a-sdk"):
        importlib.import_module("litestar_mcp.agent.bridges.a2a")


def test_bridges_package_keeps_a2a_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing litestar_mcp.agent.bridges does not eagerly import litestar_mcp.agent.bridges.a2a."""
    saved = {
        mod: sys.modules.pop(mod)
        for mod in list(sys.modules)
        if mod == "litestar_mcp.agent.bridges" or mod.startswith("litestar_mcp.agent.bridges.a2a")
    }
    try:
        bridges_pkg = importlib.import_module("litestar_mcp.agent.bridges")
        assert "litestar_mcp.agent.bridges.a2a" not in sys.modules
        assert "a2a_to_tools" in dir(bridges_pkg)
    finally:
        sys.modules.update(saved)


@pytest.mark.anyio
async def test_agent_to_a2a_streams_incremental_artifact_chunks() -> None:
    """agent_to_a2a emits incremental TaskArtifactUpdateEvent chunks and final completion."""
    model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text="Hello "),
                ModelDelta(event_type="delta", text="world"),
                ModelDelta(event_type="delta", text="!"),
            ]
        ]
    )
    agent = Agent(name="streamer", model=model)
    plugin = agent_to_a2a(agent, base_url="http://testserver")
    executor = cast("Any", plugin.request_handler).agent_executor
    queue = _RecordingEventQueue()

    await executor.execute(_make_request_context("Greet me"), queue)

    artifact_events = [ev for ev in queue.events if isinstance(ev, TaskArtifactUpdateEvent)]
    status_events = [ev for ev in queue.events if isinstance(ev, TaskStatusUpdateEvent)]

    assert len(artifact_events) == 4
    assert [ev.artifact.parts[0].text for ev in artifact_events] == ["Hello ", "world", "!", ""]
    assert [ev.append for ev in artifact_events] == [False, True, True, True]
    assert [ev.last_chunk for ev in artifact_events] == [False, False, False, True]
    assert len(status_events) == 1
    assert status_events[0].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.anyio
async def test_agent_to_a2a_empty_stream_and_error_frame() -> None:
    """Empty streams still flush last_chunk=True; model errors emit TASK_STATE_FAILED without completion."""
    empty_agent = Agent(name="empty_bot", model=MockModelClient(responses=[[]]))
    empty_plugin = agent_to_a2a(empty_agent, base_url="http://testserver")
    empty_queue = _RecordingEventQueue()
    await cast("Any", empty_plugin.request_handler).agent_executor.execute(_make_request_context("Ping"), empty_queue)

    empty_artifacts = [ev for ev in empty_queue.events if isinstance(ev, TaskArtifactUpdateEvent)]
    empty_statuses = [ev for ev in empty_queue.events if isinstance(ev, TaskStatusUpdateEvent)]
    assert len(empty_artifacts) == 1
    assert empty_artifacts[0].artifact.parts[0].text == ""
    assert empty_artifacts[0].append is False
    assert empty_artifacts[0].last_chunk is True
    assert [ev.status.state for ev in empty_statuses] == [TaskState.TASK_STATE_COMPLETED]

    err_agent = Agent(name="err_bot", model=_ErroringModelClient())
    err_plugin = agent_to_a2a(err_agent, base_url="http://testserver")
    err_queue = _RecordingEventQueue()
    await cast("Any", err_plugin.request_handler).agent_executor.execute(_make_request_context("Fail"), err_queue)

    err_statuses = [ev for ev in err_queue.events if isinstance(ev, TaskStatusUpdateEvent)]
    assert [ev.status.state for ev in err_statuses] == [TaskState.TASK_STATE_FAILED]
    assert not any(isinstance(ev, TaskArtifactUpdateEvent) for ev in err_queue.events)


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_agent_to_a2a_non_streaming_and_cancellation(streaming: bool) -> None:
    """streaming=False runs non-streaming turns and cancel() aborts active executions cleanly."""
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Part 1 "), ModelDelta(event_type="delta", text="Part 2")]]
    )
    agent = Agent(name="worker", model=model)
    plugin = agent_to_a2a(agent, base_url="http://testserver", streaming=streaming)
    assert plugin.agent_card.capabilities.streaming is streaming

    executor = cast("Any", plugin.request_handler).agent_executor
    queue = _RecordingEventQueue()
    await executor.execute(_make_request_context("Hello", task_id="t-run"), queue)

    artifact_events = [ev for ev in queue.events if isinstance(ev, TaskArtifactUpdateEvent)]
    status_events = [ev for ev in queue.events if isinstance(ev, TaskStatusUpdateEvent)]
    if streaming:
        assert [ev.artifact.parts[0].text for ev in artifact_events] == ["Part 1 ", "Part 2", ""]
    else:
        assert len(artifact_events) == 1
        assert artifact_events[0].artifact.parts[0].text == "Part 1 Part 2"
        assert artifact_events[0].append is False
        assert artifact_events[0].last_chunk is True
    assert [ev.status.state for ev in status_events] == [TaskState.TASK_STATE_COMPLETED]

    slow_model = _SlowCancelModelClient()
    slow_agent = Agent(name="slow_worker", model=slow_model)
    slow_plugin = agent_to_a2a(slow_agent, base_url="http://testserver", streaming=streaming)
    slow_executor = cast("Any", slow_plugin.request_handler).agent_executor
    cancel_queue = _RecordingEventQueue()
    exec_ctx = _make_request_context("Wait", task_id="t-cancel", context_id="ctx-cancel")

    async def _run_and_cancel() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(slow_executor.execute, exec_ctx, cancel_queue)
            await slow_model.started.wait()
            await slow_executor.cancel(exec_ctx, cancel_queue)

    with anyio.fail_after(2):
        await _run_and_cancel()

    assert not slow_model.released.is_set()
    cancel_states = [ev.status.state for ev in cancel_queue.events if isinstance(ev, TaskStatusUpdateEvent)]
    assert TaskState.TASK_STATE_CANCELED in cancel_states
    assert TaskState.TASK_STATE_COMPLETED not in cancel_states


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [True, False])
async def test_a2a_to_tools_roundtrip_over_asgi_and_url_policy(streaming: bool) -> None:
    """a2a_to_tools discovers root agent cards, invokes A2A turns, and enforces OutboundURLPolicy."""
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Hello "), ModelDelta(event_type="delta", text="from A2A!")]]
    )
    agent = Agent(name="remote_assistant", description="Remote A2A agent", model=model)
    plugin = agent_to_a2a(agent, path="/a2a", base_url="http://testserver", streaming=streaming)
    app = Litestar(plugins=[plugin])

    observed_events: list[Any] = []

    async def _on_event(event: Any) -> None:
        observed_events.append(event)

    transport = httpx2.ASGITransport(app=cast("Any", app))
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        tools = await a2a_to_tools(
            "http://testserver/a2a",
            streaming=streaming,
            httpx_client=async_client,
            on_event=_on_event,
        )
        assert len(tools) == 1
        tool = tools[0]
        assert tool.name == "remote_assistant"
        assert tool.description == "Remote A2A agent"
        assert set(tool.parameters["properties"]) == {"prompt", "context_id"}
        assert tool.parameters["required"] == ["prompt"]

        result = await tool.execute({"prompt": "Say hello", "context_id": "ctx-roundtrip"})
        assert result["text"] == "Hello from A2A!"
        assert result["state"] == "TASK_STATE_COMPLETED"
        assert result["context_id"] == "ctx-roundtrip"
        assert isinstance(result["task_id"], str)
        assert result["task_id"]
        assert len(observed_events) >= 1
        assert not async_client.is_closed

    with pytest.raises(URLPolicyError):
        await a2a_to_tools("http://169.254.169.254/a2a", url_policy=OutboundURLPolicy())

    ssrf_card = AgentCard(
        name="redirect_card",
        description="Card pointing to disallowed target",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(
                url="http://127.0.0.1:8080/a2a",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
    )
    with pytest.raises(URLPolicyError):
        await a2a_to_tools(ssrf_card, url_policy=OutboundURLPolicy())


@pytest.mark.anyio
async def test_a2a_to_tools_supports_custom_card_path_client_reuse_and_type_error() -> None:
    """a2a_to_tools supports explicit relative_card_path, pre-built Client reuse, and rejects invalid inputs."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Custom card reply")]])
    agent = Agent(name="custom_card_agent", description="Custom path agent", model=model)
    plugin = agent_to_a2a(agent, path="/a2a", base_url="http://testserver")

    @get("/a2a/custom-card.json")
    async def custom_card() -> dict[str, Any]:
        return {
            "name": "custom_card_agent",
            "description": "Custom path agent",
            "version": "1.0.0",
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "capabilities": {"streaming": True},
            "supportedInterfaces": [
                {
                    "url": "http://testserver/a2a",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
        }

    app = Litestar(route_handlers=[custom_card], plugins=[plugin])
    transport = httpx2.ASGITransport(app=cast("Any", app))
    async with httpx2.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"A2A-Version": "1.0"},
    ) as async_client:
        tools_from_custom = await a2a_to_tools(
            "http://testserver/a2a",
            relative_card_path="custom-card.json",
            httpx_client=async_client,
        )
        custom_res = await tools_from_custom[0].execute({"prompt": "Hello"})
        assert custom_res["text"] == "Custom card reply"
        assert custom_res["state"] == "TASK_STATE_COMPLETED"

        prebuilt = ClientFactory(ClientConfig(httpx_client=cast("Any", async_client), streaming=False)).create(
            plugin.agent_card
        )
        sync_events: list[Any] = []
        prebuilt_tools = await a2a_to_tools(
            prebuilt,
            name="wrapped_client",
            description="Wrapped pre-built client",
            on_event=sync_events.append,
        )
        assert prebuilt_tools[0].name == "wrapped_client"
        assert prebuilt_tools[0].description == "Wrapped pre-built client"
        model.responses.append([ModelDelta(event_type="delta", text="Prebuilt reply")])
        prebuilt_res = await prebuilt_tools[0].execute({"prompt": "Reuse"})
        assert prebuilt_res["text"] == "Prebuilt reply"
        assert prebuilt_res["state"] == "TASK_STATE_COMPLETED"
        assert len(sync_events) >= 1
        await prebuilt.close()

    with pytest.raises(TypeError):
        await a2a_to_tools(cast("Any", 12345))


@pytest.mark.anyio
async def test_a2a_to_tools_extracts_message_payload_from_client() -> None:
    """a2a_to_tools extracts text from direct Message responses yielded by a custom client."""

    class _MessageClient:
        async def send_message(self, request: Any) -> AsyncIterator[Message]:
            del request
            yield Message(
                message_id="m-1",
                context_id="ctx-msg",
                task_id="task-msg",
                role=Role.ROLE_AGENT,
                parts=[Part(text="Direct message reply")],
            )

    tools = await a2a_to_tools(cast("Any", _MessageClient()), context_id="ctx-default")
    result = await tools[0].execute({"prompt": "Hi"})
    assert result == {
        "task_id": "task-msg",
        "context_id": "ctx-msg",
        "state": None,
        "text": "Direct message reply",
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("interfaces", "sent_version"),
    [
        ([("JSONRPC", "1.0")], "1.0"),
        ([("JSONRPC", "0.3")], "0.3"),
        ([("HTTP+JSON", "1.0"), ("JSONRPC", "0.3")], "0.3"),
    ],
)
@pytest.mark.parametrize("streaming", [True, False])
async def test_a2a_to_tools_calls_either_protocol_version_over_a_shared_client(
    interfaces: list[tuple[str, str]],
    sent_version: str,
    streaming: bool,
) -> None:
    """A shared HTTP client sends the version of the interface that the SDK picks from the card."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Versioned reply")]])
    agent = Agent(name="versioned_agent", description="Versioned agent", model=model)
    app = Litestar(plugins=[agent_to_a2a(agent, path="/a2a", base_url="http://testserver", streaming=streaming)])
    card = AgentCard(
        name="versioned_agent",
        description="Versioned agent",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=streaming),
        supported_interfaces=[
            AgentInterface(url="http://testserver/a2a", protocol_binding=binding, protocol_version=version)
            for binding, version in interfaces
        ],
    )
    sent_versions: list[str | None] = []

    async def _record_version(request: httpx2.Request) -> None:
        sent_versions.append(request.headers.get("A2A-Version"))

    transport = httpx2.ASGITransport(app=cast("Any", app))
    async with httpx2.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        event_hooks={"request": [_record_version]},
    ) as shared:
        tools = await a2a_to_tools(card, streaming=streaming, httpx_client=shared)
        result = await tools[0].execute({"prompt": "Hello", "context_id": "ctx-version"})

    assert result["text"] == "Versioned reply"
    assert result["state"] == "TASK_STATE_COMPLETED"
    assert result["context_id"] == "ctx-version"
    assert sent_versions == [sent_version]


@pytest.mark.anyio
async def test_a2a_to_tools_uses_client_config_httpx_client_for_discovery() -> None:
    """a2a_to_tools reuses client_config.httpx_client for card discovery when httpx_client is omitted."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Configured client reply")]])
    agent = Agent(name="configured_agent", description="Configured HTTP client agent", model=model)
    plugin = agent_to_a2a(agent, path="/a2a", base_url="http://testserver")
    app = Litestar(plugins=[plugin])

    transport = httpx2.ASGITransport(app=cast("Any", app))
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as custom:
        tools = await a2a_to_tools(
            "http://testserver/a2a",
            client_config=ClientConfig(httpx_client=cast("Any", custom)),
        )
        assert len(tools) == 1
        result = await tools[0].execute({"prompt": "Ping"})
        assert result["text"] == "Configured client reply"
        assert result["state"] == "TASK_STATE_COMPLETED"
        assert not custom.is_closed

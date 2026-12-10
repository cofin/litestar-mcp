"""Unit tests for ACP protocol bridges and lazy public exports."""

import builtins
import sys
from collections.abc import Callable
from typing import Any, cast

import anyio
import pytest
from litestar.testing import create_test_client

from litestar_mcp.acp.client import ACPClient
from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.agent.bridges.acp import acp_to_a2a, acp_to_tools, agent_to_acp
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.sessions import MemorySessionStore
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import Tool
from tests.unit.test_acp_connection import make_duplex_connections as _make_duplex_connections


def _send_rpc(ws: Any, payload: dict[str, Any]) -> None:
    """Encode and send a JSON-RPC message over a test WebSocket."""
    ws.send_text(encode_json(payload).decode("utf-8"))


@pytest.mark.parametrize("target_kind", ["agent", "group"])
def test_agent_to_acp_mounts_route_completes_round_trip_and_preserves_tools(target_kind: str) -> None:
    """agent_to_acp exposes both Agent and AgentGroup over /acp without mutating target tools."""
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Hello "), ModelDelta(event_type="delta", text="bridge")]]
    )

    def echo_tool(text: str) -> str:
        """Echo input text."""
        return text

    existing_tool = Tool(echo_tool)
    if target_kind == "agent":
        solo = Agent(name="solo", instructions="Be concise.", model=model, tools=[existing_tool])
        target: Agent | AgentGroup = solo
        original_tools = list(solo.tools)
    else:
        coordinator = Agent(name="lead", instructions="Route.", model=model, tools=[existing_tool])
        specialist = Agent(name="coder", instructions="Code.", model=model)
        target = AgentGroup(coordinator=coordinator, specialists=[specialist])
        original_tools = list(coordinator.tools)

    plugin = agent_to_acp(target, path="/acp")
    assert isinstance(plugin, LitestarACP)
    assert plugin.config.path == "/acp"

    with create_test_client(plugins=[plugin]) as client, client.websocket_connect("/acp") as ws:
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
        )
        init_resp = decode_json(ws.receive_text())
        assert init_resp["result"]["protocolVersion"] == 1

        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": "/workspace"},
            },
        )
        new_resp = decode_json(ws.receive_text())
        session_id = new_resp["result"]["sessionId"]

        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Hi"}]},
            },
        )

        chunks: list[str] = []
        prompt_resp: dict[str, Any] | None = None
        while prompt_resp is None:
            msg = decode_json(ws.receive_text())
            if msg.get("id") == 3:
                prompt_resp = msg
            elif msg.get("method") == "session/update":
                update = msg["params"]["update"]
                if update.get("sessionUpdate") == "agent_message_chunk":
                    chunks.append(update["content"]["text"])

        assert prompt_resp["result"]["stopReason"] == "end_turn"
        assert "".join(chunks) == "Hello bridge"

    if isinstance(target, Agent):
        assert list(target.tools) == original_tools
    else:
        assert list(target.coordinator.tools) == original_tools


def test_agent_to_acp_forwards_config_and_runtime_options() -> None:
    """agent_to_acp applies explicit runtime/config or builds ACPConfig from keyword arguments."""
    agent = Agent(name="configured", instructions="Help.")
    plugin = agent_to_acp(
        agent,
        path="/custom-acp",
        allowed_hosts=("example.com",),
        allowed_origins=("https://example.com",),
        auth={"required": True},
        route_opt={"team": "platform"},
    )
    assert plugin.config.path == "/custom-acp"
    assert plugin.config.allowed_hosts == ("example.com",)
    assert plugin.config.allowed_origins == ("https://example.com",)
    assert plugin.config.auth == {"required": True}
    assert plugin.config.route_opt == {"team": "platform"}

    explicit_runtime = AgentRuntime(agent)
    explicit_config = ACPConfig(path="/override-acp")
    override_plugin = agent_to_acp(agent, runtime=explicit_runtime, config=explicit_config)
    assert override_plugin.runtime is explicit_runtime
    assert override_plugin.config is explicit_config


def _noop_guard(_connection: Any, _handler: Any) -> None:
    """No-op Litestar guard used to test conflicting agent_to_acp config overrides."""
    del _connection, _handler


@pytest.mark.parametrize(
    ("kwargs_factory", "match"),
    [
        (lambda agent: {"runtime": AgentRuntime(agent), "sessions": MemorySessionStore()}, "runtime"),
        (lambda _agent: {"config": ACPConfig(), "path": "/custom"}, "config"),
        (lambda _agent: {"config": ACPConfig(), "allowed_hosts": ("example.com",)}, "config"),
        (lambda _agent: {"config": ACPConfig(), "allowed_origins": ("https://example.com",)}, "config"),
        (lambda _agent: {"config": ACPConfig(), "guards": (_noop_guard,)}, "config"),
        (lambda _agent: {"config": ACPConfig(), "auth": {"required": True}}, "config"),
        (lambda _agent: {"config": ACPConfig(), "route_opt": {"team": "platform"}}, "config"),
    ],
)
def test_agent_to_acp_rejects_conflicting_arguments(
    kwargs_factory: Callable[[Agent], dict[str, Any]],
    match: str,
) -> None:
    """agent_to_acp raises ValueError when runtime+sessions or config+builder overrides are combined."""
    agent = Agent(name="configured", instructions="Help.")
    with pytest.raises(ValueError, match=match):
        agent_to_acp(agent, **kwargs_factory(agent))


@pytest.mark.anyio
async def test_acp_to_tools_lazy_session_explicit_override_and_streaming() -> None:
    """acp_to_tools builds a valid Tool, lazily creates/reuses sessions, and aggregates chunks."""
    created_cwds: list[str] = []
    prompt_calls: list[tuple[str, str]] = []
    observed_updates: list[dict[str, Any]] = []

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        if method == "session/new":
            created_cwds.append(params["cwd"])
            return {"sessionId": f"sess-{len(created_cwds)}"}
        if method == "session/prompt":
            sid = params["sessionId"]
            text = params["prompt"][0]["text"]
            prompt_calls.append((sid, text))
            await conn.send_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "thinking"},
                    },
                },
            )
            await conn.send_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"Echo: {text}"},
                    },
                },
            )
            await conn.send_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "!"},
                    },
                },
            )
            return {"stopReason": "end_turn"}
        raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Unexpected method: {method}")

    client_conn, server_conn = _make_duplex_connections(server_on_request=on_request)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                tools = acp_to_tools(
                    acp_client,
                    cwd="/repo",
                    name="remote_coder",
                    description="Delegate coding tasks.",
                    on_update=observed_updates.append,
                )
                assert len(tools) == 1
                tool = tools[0]
                assert tool.name == "remote_coder"
                assert tool.description == "Delegate coding tasks."
                assert tool.parameters["required"] == ["prompt"]
                assert set(tool.parameters["properties"].keys()) == {"prompt", "session_id"}

                first = await tool(prompt="hello")
                second = await tool(prompt="again")
                third = await tool(prompt="explicit", session_id="custom-99")

                assert first == {"session_id": "sess-1", "stop_reason": "end_turn", "text": "Echo: hello!"}
                assert second == {"session_id": "sess-1", "stop_reason": "end_turn", "text": "Echo: again!"}
                assert third == {"session_id": "custom-99", "stop_reason": "end_turn", "text": "Echo: explicit!"}
                assert created_cwds == ["/repo"]
                assert prompt_calls == [
                    ("sess-1", "hello"),
                    ("sess-1", "again"),
                    ("custom-99", "explicit"),
                ]
                assert len(observed_updates) == 9
        finally:
            await server_conn.close()


@pytest.mark.anyio
async def test_acp_to_tools_propagates_acp_errors() -> None:
    """acp_to_tools propagates ACPError from the remote ACP agent instead of swallowing it."""

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del params, conn
        if method == "session/prompt":
            raise ACPError(ACP_RESOURCE_NOT_FOUND, "Unknown session")
        return {"sessionId": "sess-err"}

    client_conn, server_conn = _make_duplex_connections(server_on_request=on_request)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                [tool] = acp_to_tools(acp_client, session_id="missing-session")
                with pytest.raises(ACPError, match="Unknown session") as exc_info:
                    await tool(prompt="fail")
                assert exc_info.value.code == ACP_RESOURCE_NOT_FOUND
        finally:
            await server_conn.close()


@pytest.mark.anyio
async def test_acp_to_tools_creates_one_lazy_session_per_owner() -> None:
    """acp_to_tools keeps each calling owner on its own lazily created ACP session."""
    created_sessions: list[str] = []

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del params, conn
        if method == "session/new":
            created_sessions.append(f"sess-{len(created_sessions) + 1}")
            return {"sessionId": created_sessions[-1]}
        return {"stopReason": "end_turn"}

    client_conn, server_conn = _make_duplex_connections(server_on_request=on_request)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                [tool] = acp_to_tools(acp_client)
                alice = ToolContext(user="alice")
                bob = ToolContext(user="bob")

                first = await tool.execute({"prompt": "from alice"}, context=alice)
                second = await tool.execute({"prompt": "from bob"}, context=bob)
                third = await tool.execute({"prompt": "alice again"}, context=alice)

                assert [first["session_id"], second["session_id"], third["session_id"]] == [
                    "sess-1",
                    "sess-2",
                    "sess-1",
                ]
                assert created_sessions == ["sess-1", "sess-2"]
        finally:
            await server_conn.close()


class _EventCollector:
    """Minimal A2A EventQueue stub collecting enqueued events."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def enqueue_event(self, event: Any) -> None:
        self.events.append(event)


def _make_echo_acp_server(
    created_sessions: list[str],
    cancelled_sessions: list[str],
    *,
    cancel_received: anyio.Event | None = None,
) -> tuple[
    Callable[[str, dict[str, Any], ACPConnection], Any],
    Callable[[str, dict[str, Any], ACPConnection], Any],
]:
    """Create in-memory ACP request and notification handlers for A2A bridge tests."""

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        if method == "session/new":
            sid = f"acp-sess-{len(created_sessions) + 1}"
            created_sessions.append(sid)
            return {"sessionId": sid}
        if method == "session/prompt":
            sid = params["sessionId"]
            prompt_text = params["prompt"][0]["text"]
            for piece in (f"[{sid}] ", prompt_text.upper()):
                await conn.send_notification(
                    "session/update",
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": piece},
                        },
                    },
                )
            return {"stopReason": "end_turn"}
        raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Unexpected method: {method}")

    async def on_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
        del conn
        if method == "session/cancel":
            cancelled_sessions.append(params["sessionId"])
            if cancel_received is not None:
                cancel_received.set()

    return on_request, on_notification


def _make_a2a_call_context(owner: str | None) -> Any:
    """Build an A2A `ServerCallContext` with an authenticated `User` when `owner` is set."""
    from a2a.auth.user import User
    from a2a.server.context import ServerCallContext

    if owner is None:
        return ServerCallContext()

    owner_name = owner

    class _AuthenticatedUser(User):
        @property
        def user_name(self) -> str:
            return owner_name

        @property
        def is_authenticated(self) -> bool:
            return True

    return ServerCallContext(user=_AuthenticatedUser())


async def _run_a2a_turn(
    executor: Any,
    task_id: str,
    context_id: str,
    text: str,
    *,
    owner: str | None = None,
) -> tuple[list[Any], str]:
    from a2a.server.agent_execution import RequestContext
    from a2a.types import TaskArtifactUpdateEvent

    queue = _EventCollector()
    ctx = RequestContext(call_context=_make_a2a_call_context(owner), task_id=task_id, context_id=context_id)
    setattr(ctx, "get_user_input", lambda: text)
    await executor.execute(ctx, queue)
    combined = "".join(ev.artifact.parts[0].text for ev in queue.events if isinstance(ev, TaskArtifactUpdateEvent))
    return queue.events, combined


@pytest.mark.anyio
async def test_acp_to_a2a_executes_reuses_context_and_isolates_owners() -> None:
    """acp_to_a2a maps A2A contexts per owner to distinct ACP sessions and streams artifacts."""
    pytest.importorskip("a2a")
    from a2a.types import Task, TaskState, TaskStatusUpdateEvent

    from litestar_mcp.a2a import LitestarA2A

    created_sessions: list[str] = []
    cancelled_sessions: list[str] = []
    on_request, on_notification = _make_echo_acp_server(created_sessions, cancelled_sessions)

    client_conn, server_conn = _make_duplex_connections(
        server_on_request=on_request,
        server_on_notification=on_notification,
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                plugin = acp_to_a2a(
                    acp_client,
                    name="acp-peer",
                    description="ACP agent bridged to A2A",
                    base_url="https://api.example.com",
                    path="/a2a/acp",
                    cwd="/work",
                    enable_http_json=True,
                )
                assert isinstance(plugin, LitestarA2A)
                assert plugin.agent_card.name == "acp-peer"
                assert plugin.config.path == "/a2a/acp"
                assert len(plugin.agent_card.supported_interfaces) == 2

                executor = cast("Any", plugin.request_handler).agent_executor
                events_1, text_1 = await _run_a2a_turn(executor, "t-1", "ctx-alpha", "hello", owner="alice")
                _, text_2 = await _run_a2a_turn(executor, "t-2", "ctx-beta", "world", owner="alice")
                _, text_3 = await _run_a2a_turn(executor, "t-3", "ctx-alpha", "again", owner="alice")
                _, text_bob = await _run_a2a_turn(executor, "t-4", "ctx-alpha", "bob-turn", owner="bob")

                assert created_sessions == ["acp-sess-1", "acp-sess-2", "acp-sess-3"]
                assert isinstance(events_1[0], Task)
                assert isinstance(events_1[-1], TaskStatusUpdateEvent)
                assert events_1[-1].status.state == TaskState.TASK_STATE_COMPLETED
                assert text_1 == "[acp-sess-1] HELLO"
                assert text_2 == "[acp-sess-2] WORLD"
                assert text_3 == "[acp-sess-1] AGAIN"
                assert text_bob == "[acp-sess-3] BOB-TURN"
        finally:
            await server_conn.close()


def _make_blocking_cancel_acp_server(
    expected_sessions: int,
) -> tuple[
    Callable[[str, dict[str, Any], ACPConnection], Any],
    Callable[[str, dict[str, Any], ACPConnection], Any],
    list[str],
    list[str],
    dict[str, anyio.Event],
    dict[str, anyio.Event],
    anyio.Event,
]:
    """Create an in-memory ACP server whose prompts block until cancelled or explicitly released."""
    created_sessions: list[str] = []
    cancelled_sessions: list[str] = []
    started_by_session: dict[str, anyio.Event] = {}
    release_by_session: dict[str, anyio.Event] = {}
    cancel_flags: dict[str, bool] = {}
    all_created = anyio.Event()

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del conn
        if method == "session/new":
            sid = f"acp-sess-{len(created_sessions) + 1}"
            created_sessions.append(sid)
            started_by_session[sid] = anyio.Event()
            release_by_session[sid] = anyio.Event()
            if len(created_sessions) >= expected_sessions:
                all_created.set()
            return {"sessionId": sid}
        if method == "session/prompt":
            sid = params["sessionId"]
            started_by_session[sid].set()
            await release_by_session[sid].wait()
            return {"stopReason": "cancelled" if cancel_flags.get(sid) else "end_turn"}
        raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Unexpected method: {method}")

    async def on_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
        del conn
        if method == "session/cancel":
            sid = params["sessionId"]
            cancelled_sessions.append(sid)
            cancel_flags[sid] = True
            if sid in release_by_session:
                release_by_session[sid].set()

    return (
        on_request,
        on_notification,
        created_sessions,
        cancelled_sessions,
        started_by_session,
        release_by_session,
        all_created,
    )


@pytest.mark.anyio
async def test_acp_to_a2a_cancel_targets_caller_owner_session() -> None:
    """acp_to_a2a cancel targets only an active matching (owner, task_id) and emits one canceled status."""
    pytest.importorskip("a2a")
    from a2a.server.agent_execution import RequestContext
    from a2a.types import TaskState, TaskStatusUpdateEvent

    (
        on_request,
        on_notification,
        created_sessions,
        cancelled_sessions,
        started_by_session,
        release_by_session,
        all_created,
    ) = _make_blocking_cancel_acp_server(expected_sessions=2)

    client_conn, server_conn = _make_duplex_connections(
        server_on_request=on_request,
        server_on_notification=on_notification,
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                plugin = acp_to_a2a(
                    acp_client,
                    name="acp-peer",
                    description="ACP agent bridged to A2A",
                    base_url="https://api.example.com",
                    path="/a2a/acp",
                    cwd="/work",
                )
                executor = cast("Any", plugin.request_handler).agent_executor
                q_alice, q_bob = _EventCollector(), _EventCollector()
                ctx_alice = RequestContext(
                    call_context=_make_a2a_call_context("alice"),
                    task_id="t-alice",
                    context_id="ctx-shared",
                )
                setattr(ctx_alice, "get_user_input", lambda: "alice-turn")
                ctx_bob = RequestContext(
                    call_context=_make_a2a_call_context("bob"),
                    task_id="t-bob",
                    context_id="ctx-shared",
                )
                setattr(ctx_bob, "get_user_input", lambda: "bob-turn")

                async def _drive_cancels() -> None:
                    await all_created.wait()
                    alice_sid, bob_sid = created_sessions[0], created_sessions[1]
                    await started_by_session[alice_sid].wait()
                    await started_by_session[bob_sid].wait()

                    ctx_unknown = RequestContext(
                        call_context=_make_a2a_call_context("bob"),
                        task_id="t-unknown",
                        context_id="ctx-shared",
                    )
                    await executor.cancel(ctx_unknown, _EventCollector())
                    await anyio.sleep(0.02)
                    assert cancelled_sessions == []

                    await executor.cancel(ctx_bob, q_bob)
                    release_by_session[alice_sid].set()

                with anyio.fail_after(3.0):
                    async with anyio.create_task_group() as run_tg:
                        run_tg.start_soon(executor.execute, ctx_alice, q_alice)
                        run_tg.start_soon(executor.execute, ctx_bob, q_bob)
                        run_tg.start_soon(_drive_cancels)

                assert cancelled_sessions == [created_sessions[1]]
                alice_statuses = [ev.status.state for ev in q_alice.events if isinstance(ev, TaskStatusUpdateEvent)]
                bob_statuses = [ev.status.state for ev in q_bob.events if isinstance(ev, TaskStatusUpdateEvent)]
                assert alice_statuses == [TaskState.TASK_STATE_COMPLETED]
                assert bob_statuses == [TaskState.TASK_STATE_CANCELED]
        finally:
            await server_conn.close()


@pytest.mark.anyio
async def test_acp_to_a2a_remote_cancelled_stop_reason_emits_canceled() -> None:
    """Remote ACP stopReason='cancelled' without A2A cancel() emits TASK_STATE_CANCELED."""
    pytest.importorskip("a2a")
    from a2a.types import TaskState, TaskStatusUpdateEvent

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del params, conn
        if method == "session/new":
            return {"sessionId": "acp-remote-cancel"}
        if method == "session/prompt":
            return {"stopReason": "cancelled"}
        raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Unexpected method: {method}")

    client_conn, server_conn = _make_duplex_connections(server_on_request=on_request)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                plugin = acp_to_a2a(
                    acp_client,
                    name="acp-peer",
                    description="ACP agent bridged to A2A",
                    base_url="https://api.example.com",
                    path="/a2a/acp",
                    cwd="/work",
                )
                executor = cast("Any", plugin.request_handler).agent_executor
                events, _ = await _run_a2a_turn(executor, "t-remote", "ctx-remote", "hello", owner="alice")
                statuses = [ev.status.state for ev in events if isinstance(ev, TaskStatusUpdateEvent)]
                assert statuses == [TaskState.TASK_STATE_CANCELED]
        finally:
            await server_conn.close()


@pytest.mark.anyio
async def test_acp_to_tools_serializes_concurrent_prompts_on_shared_session() -> None:
    """Concurrent acp_to_tools invocations on the same session_id serialize without mixing updates."""
    in_flight = 0
    max_in_flight = 0

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        nonlocal in_flight, max_in_flight
        if method == "session/new":
            return {"sessionId": "shared-sess"}
        if method == "session/prompt":
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                text = params["prompt"][0]["text"]
                await conn.send_notification(
                    "session/update",
                    {
                        "sessionId": params["sessionId"],
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"{text}-1:"},
                        },
                    },
                )
                await anyio.lowlevel.checkpoint()
                await conn.send_notification(
                    "session/update",
                    {
                        "sessionId": params["sessionId"],
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"{text}-2"},
                        },
                    },
                )
                return {"stopReason": "end_turn"}
            finally:
                in_flight -= 1
        raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Unexpected method: {method}")

    client_conn, server_conn = _make_duplex_connections(server_on_request=on_request)
    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        try:
            async with ACPClient.from_connection(client_conn) as acp_client:
                prompt_tool = acp_to_tools(acp_client, session_id="shared-sess")[0]
                results: dict[str, dict[str, Any]] = {}

                async def _call(label: str) -> None:
                    results[label] = await prompt_tool(prompt=label)

                async with anyio.create_task_group() as call_tg:
                    call_tg.start_soon(_call, "alpha")
                    call_tg.start_soon(_call, "beta")

                assert max_in_flight == 1
                assert results["alpha"]["text"] == "alpha-1:alpha-2"
                assert results["beta"]["text"] == "beta-1:beta-2"
        finally:
            await server_conn.close()


def test_acp_to_a2a_raises_missing_dependency_when_a2a_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """acp_to_a2a raises MissingDependencyError(package='a2a-sdk', extra='a2a') when a2a is unavailable."""
    real_import = builtins.__import__

    def _blocked_import(
        name: str,
        globals_dict: dict[str, Any] | None = None,
        locals_dict: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "a2a" or name.startswith("a2a."):
            raise ImportError(name)
        return real_import(name, globals_dict, locals_dict, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    fake_client = cast("ACPClient", object())

    with pytest.raises(MissingDependencyError, match="a2a-sdk") as exc_info:
        acp_to_a2a(
            fake_client,
            name="peer",
            description="desc",
            base_url="https://api.example.com",
        )
    assert "litestar-mcp[a2a]" in str(exc_info.value)


@pytest.mark.parametrize("symbol", ["agent_to_acp", "acp_to_tools", "acp_to_a2a"])
def test_agent_bridges_init_lazy_exports_keep_acp_a2a_and_websockets_unloaded(symbol: str) -> None:
    """Importing litestar_mcp.agent.bridges stays lazy and resolves ACP bridge symbols on demand."""
    prefixes = (
        "litestar_mcp.agent.bridges",
        "litestar_mcp.acp",
        "litestar_mcp.a2a",
        "websockets",
        "a2a",
    )
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if mod.startswith(prefixes)}
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.agent.bridges as bridges_pkg

        assert "litestar_mcp.acp" not in sys.modules
        assert "litestar_mcp.agent.bridges.acp" not in sys.modules
        assert "websockets" not in sys.modules
        assert "a2a" not in sys.modules
        assert symbol in bridges_pkg.__all__
        assert symbol in dir(bridges_pkg)

        resolved = getattr(bridges_pkg, symbol)
        assert callable(resolved)
        assert "websockets" not in sys.modules
        assert "a2a" not in sys.modules

        missing_attr = "does_not_exist"
        with pytest.raises(
            AttributeError,
            match=r"module 'litestar_mcp\.agent\.bridges' has no attribute 'does_not_exist'",
        ):
            getattr(bridges_pkg, missing_attr)
    finally:
        for mod in list(sys.modules.keys()):
            if mod.startswith(prefixes):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)

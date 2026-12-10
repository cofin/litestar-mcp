"""Unit tests for ACPService protocol dispatch, session lifecycle, callbacks, and stream translation."""

from collections.abc import AsyncIterator
from typing import Any

import anyio
import msgspec
import pytest
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from litestar_mcp.acp.config import ACPConfig, ACPMCPServerPolicy
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import (
    ACP_PROTOCOL_VERSION,
    ACP_REQUEST_CANCELLED,
    ACP_RESOURCE_NOT_FOUND,
    ACP_UNSUPPORTED_PROTOCOL_VERSION,
    ACPError,
    AuthMethod,
    InitializeResult,
    SessionConfigOption,
    SessionListResult,
    SessionNewResult,
    SessionPromptResult,
)
from litestar_mcp.acp.service import ACPConnectionState, ACPService
from litestar_mcp.agent.guards import TurnBudget
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.sessions import MemorySessionStore
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import tool
from litestar_mcp.mcp.skills import Skill, SkillCatalog, SkillFile
from tests.unit.test_acp_connection import InMemoryACPTransport
from tests.unit.test_acp_tools import InMemorySkillSource


class _RecordingPeer:
    """In-memory ACPPeer recording outbound notifications and scripted client RPCs."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.notifications: list[tuple[str, Any]] = []
        self.requests: list[tuple[str, Any]] = []
        self._responses = dict(responses or {})

    async def send_notification(self, method: str, params: Any = None) -> None:
        self.notifications.append((method, params))

    async def send_request(
        self,
        method: str,
        params: Any = None,
        **kwargs: Any,
    ) -> Any:
        del kwargs
        self.requests.append((method, params))
        return self._responses.get(method, {})


def _make_paired_connection(
    service: ACPService,
    state: ACPConnectionState,
) -> tuple[
    ACPConnection,
    MemoryObjectSendStream[bytes | str | None],
    MemoryObjectReceiveStream[bytes],
]:
    c2s_send, c2s_recv = anyio.create_memory_object_stream[bytes | str | None](64)
    s2c_send, s2c_recv = anyio.create_memory_object_stream[bytes](64)
    transport = InMemoryACPTransport(c2s_recv, s2c_send)

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> Any:
        return await service.handle_request(method, params, conn, state)

    async def on_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
        await service.handle_notification(method, params, conn, state)

    conn = ACPConnection(transport, on_request=on_request, on_notification=on_notification)
    return conn, c2s_send, s2c_recv


@tool(description="Double an integer.", read_only=True)
def double_value(value: int) -> int:
    """Return twice the supplied integer."""
    return value * 2


@pytest.mark.anyio
@pytest.mark.parametrize("requested_version", [1, 2, 99])
async def test_initialize_negotiates_protocol_version_one(requested_version: int) -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    auth_methods = [AuthMethod(id="bearer", name="Bearer Token", description="Provide a bearer token.")]
    config = ACPConfig(
        name="custom-acp",
        version="1.2.3",
        mcp_server_policy=ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
    )
    service = ACPService(runtime, config=config, auth_methods=auth_methods)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    result = await service.handle_request(
        "initialize",
        {
            "protocolVersion": requested_version,
            "clientCapabilities": {"fs": {"readTextFile": True}, "terminal": True},
        },
        peer,
        state,
    )

    assert isinstance(result, InitializeResult)
    assert result.protocol_version == ACP_PROTOCOL_VERSION
    assert result.agent_capabilities.load_session is True
    assert result.agent_capabilities.mcp_capabilities.http is False
    assert result.agent_capabilities.mcp_capabilities.sse is False
    assert result.agent_info is not None
    assert result.agent_info.name == "custom-acp"
    assert result.agent_info.version == "1.2.3"
    assert [m.id for m in result.auth_methods] == ["bearer"]
    assert state.initialized is True
    assert state.client_capabilities.terminal is True
    assert state.client_capabilities.fs is not None
    assert state.client_capabilities.fs.read_text_file is True


@pytest.mark.anyio
@pytest.mark.parametrize("bad_version", [0, -1, -10])
async def test_initialize_rejects_unsupported_protocol_version(bad_version: int) -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    with pytest.raises(ACPError) as exc_info:
        await service.handle_request("initialize", {"protocolVersion": bad_version}, peer, state)

    assert exc_info.value.code == ACP_UNSUPPORTED_PROTOCOL_VERSION
    assert state.initialized is False


@pytest.mark.anyio
async def test_uninitialized_unknown_method_and_invalid_params_errors() -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    with pytest.raises(ACPError) as uninit_exc:
        await service.handle_request("session/new", {}, peer, state)
    assert uninit_exc.value.code == INVALID_REQUEST

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)

    with pytest.raises(ACPError) as unknown_exc:
        await service.handle_request("session/unknown", {}, peer, state)
    assert unknown_exc.value.code == METHOD_NOT_FOUND

    with pytest.raises(ACPError) as invalid_exc:
        await service.handle_request("session/prompt", {"sessionId": 123}, peer, state)
    assert invalid_exc.value.code == INVALID_PARAMS


@pytest.mark.anyio
async def test_authenticate_validates_configured_methods() -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime, auth_methods=[AuthMethod(id="token", name="Token")])
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)

    assert await service.handle_request("authenticate", {"methodId": "token"}, peer, state) == {}

    with pytest.raises(ACPError) as bad_exc:
        await service.handle_request("authenticate", {"methodId": "unknown"}, peer, state)
    assert bad_exc.value.code == INVALID_PARAMS


@pytest.mark.anyio
async def test_full_session_lifecycle_and_stream_translation() -> None:
    model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="thought", text="Computing double."),
                ModelDelta(event_type="tool_call", tool_name="double_value", call_id="c1", arguments={"value": 7}),
            ],
            [
                ModelDelta(event_type="delta", text="Result is "),
                ModelDelta(event_type="delta", text="14."),
            ],
        ]
    )
    agent = Agent(name="math_agent", description="Math helper", tools=[double_value], model=model)
    runtime = AgentRuntime(target=agent)
    catalog = SkillCatalog(
        sources=[
            InMemorySkillSource(
                [
                    Skill(
                        name="review",
                        description="Review code changes",
                        uri="skill://review/SKILL.md",
                        frontmatter={"name": "review", "description": "Review code changes"},
                        files=(SkillFile.from_content("review", "SKILL.md", "Review carefully."),),
                    )
                ]
            )
        ]
    )
    prompts = {
        "summarize": {
            "name": "summarize",
            "description": "Summarize text",
            "arguments": [{"name": "topic", "required": True}],
        }
    }
    service = ACPService(runtime, skill_catalog=catalog, prompts=prompts)
    peer = _RecordingPeer()
    state = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)

    created = await service.handle_request("session/new", {"cwd": "/workspace/app"}, peer, state)
    assert isinstance(created, SessionNewResult)
    session_id = created.session_id
    assert created.modes is not None
    assert created.modes.current_mode_id == "math_agent"
    assert [m.id for m in created.modes.available_modes] == ["math_agent"]

    cmd_updates = [
        p["update"]
        for m, p in peer.notifications
        if m == "session/update" and p["update"]["sessionUpdate"] == "available_commands_update"
    ]
    assert len(cmd_updates) == 1
    assert [c["name"] for c in cmd_updates[0]["availableCommands"]] == ["review", "summarize"]

    peer.notifications.clear()
    prompt_res = await service.handle_request(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "Double 7"}]},
        peer,
        state,
    )
    assert isinstance(prompt_res, SessionPromptResult)
    assert prompt_res.stop_reason == "end_turn"

    updates = [p["update"] for m, p in peer.notifications if m == "session/update"]
    update_types = [u["sessionUpdate"] for u in updates]
    assert update_types == [
        "agent_thought_chunk",
        "tool_call",
        "tool_call_update",
        "agent_message_chunk",
        "agent_message_chunk",
    ]
    assert updates[0]["content"] == {"type": "text", "text": "Computing double."}
    assert updates[1]["toolCallId"] == "c1"
    assert updates[1]["title"] == "double_value"
    assert updates[1]["status"] == "in_progress"
    assert updates[1]["rawInput"] == {"value": 7}
    assert updates[2]["toolCallId"] == "c1"
    assert updates[2]["status"] == "completed"
    assert updates[2]["rawOutput"] == 14
    assert updates[3]["content"] == {"type": "text", "text": "Result is "}
    assert updates[4]["content"] == {"type": "text", "text": "14."}


@pytest.mark.anyio
async def test_session_load_resume_list_and_fork() -> None:
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Hello back.")]])
    runtime = AgentRuntime(target=Agent(name="assistant", model=model))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/workspace/app"}, peer, state)
    session_id = created.session_id
    await service.handle_request(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "Hello"}]},
        peer,
        state,
    )

    peer.notifications.clear()
    loaded = await service.handle_request(
        "session/load", {"sessionId": session_id, "cwd": "/workspace/app"}, peer, state
    )
    assert isinstance(loaded, SessionNewResult)
    assert loaded.session_id == session_id
    replay_updates = [p["update"] for m, p in peer.notifications if m == "session/update"]
    assert [u["sessionUpdate"] for u in replay_updates[:2]] == ["user_message_chunk", "agent_message_chunk"]
    assert replay_updates[0]["content"]["text"] == "Hello"
    assert replay_updates[1]["content"]["text"] == "Hello back."

    peer.notifications.clear()
    resumed = await service.handle_request("session/resume", {"sessionId": session_id}, peer, state)
    assert isinstance(resumed, SessionNewResult)
    assert resumed.session_id == session_id
    assert peer.notifications == []

    listed = await service.handle_request("session/list", {"cwd": "/workspace/app"}, peer, state)
    assert isinstance(listed, SessionListResult)
    assert [s.session_id for s in listed.sessions] == [session_id]

    forked = await service.handle_request("session/fork", {"sessionId": session_id}, peer, state)
    assert isinstance(forked, SessionNewResult)
    assert forked.session_id != session_id

    peer.notifications.clear()
    await service.handle_request("session/load", {"sessionId": forked.session_id}, peer, state)
    fork_replays = [p["update"] for m, p in peer.notifications if m == "session/update"]
    assert [u["sessionUpdate"] for u in fork_replays[:2]] == ["user_message_chunk", "agent_message_chunk"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "extra_params"),
    [
        ("session/load", {}),
        ("session/resume", {}),
        ("session/fork", {}),
        ("session/prompt", {"prompt": [{"type": "text", "text": "hi"}]}),
        ("session/set_mode", {"modeId": "assistant"}),
        ("session/close", {}),
    ],
)
async def test_session_owner_isolation_and_close(
    method: str,
    extra_params: dict[str, Any],
) -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    alice = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))
    bob = ACPConnectionState(owner="default:bob", context=ToolContext(user="bob"), initialized=True)

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, alice)
    created = await service.handle_request("session/new", {"cwd": "/workspace"}, peer, alice)
    session_id = created.session_id

    with pytest.raises(ACPError) as foreign_exc:
        await service.handle_request(method, {"sessionId": session_id, **extra_params}, peer, bob)
    assert foreign_exc.value.code == ACP_RESOURCE_NOT_FOUND

    assert await service.handle_request("session/close", {"sessionId": session_id}, peer, alice) == {}
    with pytest.raises(ACPError) as closed_exc:
        await service.handle_request("session/close", {"sessionId": session_id}, peer, alice)
    assert closed_exc.value.code == ACP_RESOURCE_NOT_FOUND


@pytest.mark.anyio
async def test_agent_group_modes_and_transfer_update() -> None:
    coord_model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="transfer_to_agent",
                    call_id="tr1",
                    arguments={"target_agent": "sql_specialist", "reason": "SQL query"},
                )
            ]
        ]
    )
    spec_model = MockModelClient(
        responses=[
            [ModelDelta(event_type="delta", text="Handled by SQL specialist.")],
            [ModelDelta(event_type="delta", text="Direct specialist reply.")],
        ]
    )
    coordinator = Agent(name="coordinator", description="Routes requests", model=coord_model)
    specialist = Agent(name="sql_specialist", description="Writes SQL", model=spec_model)
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])
    runtime = AgentRuntime(target=group)
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)
    assert created.modes is not None
    assert created.modes.current_mode_id == "coordinator"
    assert [m.id for m in created.modes.available_modes] == ["coordinator", "sql_specialist"]

    peer.notifications.clear()
    prompt_res = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "Write SQL"}]},
        peer,
        state,
    )
    assert prompt_res.stop_reason == "end_turn"
    assert peer.requests == []
    mode_updates = [
        p["update"]
        for m, p in peer.notifications
        if m == "session/update" and p["update"]["sessionUpdate"] == "current_mode_update"
    ]
    assert mode_updates == [{"sessionUpdate": "current_mode_update", "currentModeId": "sql_specialist"}]

    peer.notifications.clear()
    await service.handle_request(
        "session/set_mode",
        {"sessionId": created.session_id, "modeId": "coordinator"},
        peer,
        state,
    )
    assert peer.notifications[-1][1]["update"] == {
        "sessionUpdate": "current_mode_update",
        "currentModeId": "coordinator",
    }

    with pytest.raises(ACPError) as bad_mode_exc:
        await service.handle_request(
            "session/set_mode",
            {"sessionId": created.session_id, "modeId": "nonexistent"},
            peer,
            state,
        )
    assert bad_mode_exc.value.code == INVALID_PARAMS


@pytest.mark.anyio
async def test_session_set_config_option() -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    options = [
        SessionConfigOption(
            id="reasoning_effort",
            name="Reasoning Effort",
            current_value="medium",
            options=[
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
            ],
        )
    ]
    service = ACPService(runtime, config_options=options)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)
    assert created.config_options[0].current_value == "medium"

    result = await service.handle_request(
        "session/set_config_option",
        {"sessionId": created.session_id, "configId": "reasoning_effort", "value": "high"},
        peer,
        state,
    )
    assert result["configOptions"][0]["currentValue"] == "high"
    assert peer.notifications[-1][1]["update"]["sessionUpdate"] == "config_option_update"
    assert peer.notifications[-1][1]["update"]["configOptions"][0]["currentValue"] == "high"

    resumed = await service.handle_request("session/resume", {"sessionId": created.session_id}, peer, state)
    assert resumed.config_options[0].current_value == "high"

    with pytest.raises(ACPError) as unknown_opt_exc:
        await service.handle_request(
            "session/set_config_option",
            {"sessionId": created.session_id, "configId": "unknown", "value": "x"},
            peer,
            state,
        )
    assert unknown_opt_exc.value.code == INVALID_PARAMS

    with pytest.raises(ACPError) as bad_val_exc:
        await service.handle_request(
            "session/set_config_option",
            {"sessionId": created.session_id, "configId": "reasoning_effort", "value": "invalid"},
            peer,
            state,
        )
    assert bad_val_exc.value.code == INVALID_PARAMS


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("permission_option", "expect_write_called", "expected_status"),
    [
        ("allow_once", True, "completed"),
        ("reject_once", False, "failed"),
    ],
)
async def test_client_tool_callback_and_permission_flow_over_acp_connection(
    permission_option: str,
    expect_write_called: bool,
    expected_status: str,
) -> None:
    model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="acp_fs_write_text_file",
                    call_id="w1",
                    arguments={"path": "notes.txt", "content": "hello"},
                )
            ],
            [ModelDelta(event_type="delta", text="Done.")],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="editor", model=model))
    service = ACPService(runtime)
    state = ACPConnectionState()
    conn, c2s_send, s2c_recv = _make_paired_connection(service, state)

    write_calls: list[dict[str, Any]] = []
    permission_calls: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    prompt_response: dict[str, Any] = {}

    async def client_driver() -> None:
        await c2s_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": 1,
                        "clientCapabilities": {"fs": {"writeTextFile": True}},
                    },
                }
            )
        )
        init_resp = decode_json(await s2c_recv.receive())
        assert init_resp["result"]["protocolVersion"] == 1

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}}))
        new_resp = decode_json(await s2c_recv.receive())
        sid = new_resp["result"]["sessionId"]

        await c2s_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Write notes"}]},
                }
            )
        )

        while True:
            msg = decode_json(await s2c_recv.receive())
            if msg.get("method") == "session/update":
                updates.append(msg["params"]["update"])
                continue
            if msg.get("method") == "session/request_permission":
                permission_calls.append(msg["params"])
                await c2s_send.send(
                    encode_json(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "selected", "optionId": permission_option}},
                        }
                    )
                )
                continue
            if msg.get("method") == "fs/write_text_file":
                write_calls.append(msg["params"])
                await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": msg["id"], "result": {}}))
                continue
            if msg.get("id") == 3:
                prompt_response.update(msg)
                break

        await c2s_send.aclose()

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)
        tg.start_soon(client_driver)

    assert len(permission_calls) == 1
    assert (len(write_calls) == 1) is expect_write_called
    assert prompt_response["result"] == {"stopReason": "end_turn"}
    tool_updates = [u for u in updates if u["sessionUpdate"] == "tool_call_update"]
    assert len(tool_updates) == 1
    assert tool_updates[0]["status"] == expected_status


@pytest.mark.anyio
async def test_mid_turn_session_cancel_returns_cancelled_stop_reason() -> None:
    stream_started = anyio.Event()

    class _SlowModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            stream_started.set()
            yield ModelDelta(event_type="delta", text="starting...")
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="unreachable")

    runtime = AgentRuntime(target=Agent(name="slow_agent", model=_SlowModelClient()))
    service = ACPService(runtime)
    state = ACPConnectionState()
    conn, c2s_send, s2c_recv = _make_paired_connection(service, state)
    prompt_response: dict[str, Any] = {}

    async def client_driver() -> None:
        await c2s_send.send(
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        )
        decode_json(await s2c_recv.receive())

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}}))
        new_resp = decode_json(await s2c_recv.receive())
        sid = new_resp["result"]["sessionId"]

        await c2s_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Take a while"}]},
                }
            )
        )

        await stream_started.wait()
        await c2s_send.send(encode_json({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}))

        while True:
            msg = decode_json(await s2c_recv.receive())
            if msg.get("id") == 3:
                prompt_response.update(msg)
                break

        await c2s_send.aclose()

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)
        tg.start_soon(client_driver)

    assert prompt_response["result"] == {"stopReason": "cancelled"}
    assert state.active_cancels == {}


@pytest.mark.anyio
async def test_budget_exceeded_maps_to_max_turn_requests_stop_reason() -> None:
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="double_value", call_id="c1", arguments={"value": 1})],
            [ModelDelta(event_type="tool_call", tool_name="double_value", call_id="c2", arguments={"value": 2})],
        ]
    )
    runtime = AgentRuntime(
        target=Agent(name="looping", tools=[double_value], model=model),
        budget=TurnBudget(max_turns=1),
    )
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)
    result = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "Loop forever"}]},
        peer,
        state,
    )
    assert isinstance(result, SessionPromptResult)
    assert result.stop_reason == "max_turn_requests"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mcp_server",
    [
        {"name": "local", "type": "stdio", "command": "uvx", "args": ["mcp-server"]},
        {"name": "remote", "type": "http", "url": "https://mcp.example.com/rpc"},
    ],
)
async def test_session_new_rejects_mcp_servers_under_default_policy(mcp_server: dict[str, Any]) -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)

    with pytest.raises(ACPError) as exc_info:
        await service.handle_request("session/new", {"mcpServers": [mcp_server]}, peer, state)

    assert exc_info.value.code == INVALID_PARAMS


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["session/resume", "session/fork"])
async def test_session_resume_and_fork_reject_mcp_servers_under_default_policy(method: str) -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/workspace"}, peer, state)

    with pytest.raises(ACPError) as exc_info:
        await service.handle_request(
            method,
            {
                "sessionId": created.session_id,
                "mcpServers": [{"name": "local", "type": "stdio", "command": "uvx", "args": ["mcp-server"]}],
            },
            peer,
            state,
        )
    assert exc_info.value.code == INVALID_PARAMS


@pytest.mark.anyio
async def test_session_close_during_prompt_does_not_resurrect_session() -> None:
    """Closing a session concurrently during session/prompt leaves it deleted."""
    started = anyio.Event()

    class _SlowModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            started.set()
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="late")

    service = ACPService(AgentRuntime(target=Agent(name="slow", model=_SlowModel())))
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/work"}, peer, state)

    prompt_result: list[SessionPromptResult] = []

    async def _run_prompt() -> None:
        res = await service.handle_request(
            "session/prompt",
            {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "go"}]},
            peer,
            state,
        )
        prompt_result.append(res)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_prompt)
        await started.wait()
        assert await service.handle_request("session/close", {"sessionId": created.session_id}, peer, state) == {}

    assert prompt_result[0].stop_reason == "cancelled"
    assert await service.session_index.get(state.owner, created.session_id) is None


@pytest.mark.anyio
async def test_session_prompt_for_unknown_session_does_not_keep_a_lock() -> None:
    service = ACPService(AgentRuntime(target=Agent(name="assistant", model=MockModelClient())))
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)

    with pytest.raises(ACPError) as exc_info:
        await service.handle_request(
            "session/prompt",
            {"sessionId": "missing-session", "prompt": [{"type": "text", "text": "hi"}]},
            peer,
            state,
        )

    assert exc_info.value.code == ACP_RESOURCE_NOT_FOUND
    assert state.prompt_locks == {}


@pytest.mark.anyio
async def test_session_prompt_queued_behind_active_turn_stops_when_connection_closes() -> None:
    """A prompt waiting on the session lock does not start a turn after the connection closes."""
    started = anyio.Event()
    model_calls: list[str] = []

    class _SlowModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            model_calls.append("call")
            started.set()
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="late")

    service = ACPService(AgentRuntime(target=Agent(name="slow", model=_SlowModel())))
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/work"}, peer, state)
    outcomes: list[str | int] = []

    async def _run_prompt() -> None:
        try:
            res = await service.handle_request(
                "session/prompt",
                {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "go"}]},
                peer,
                state,
            )
        except ACPError as exc:
            outcomes.append(exc.code)
        else:
            outcomes.append(res.stop_reason)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_prompt)
        await started.wait()
        tg.start_soon(_run_prompt)
        await anyio.wait_all_tasks_blocked()
        state.close()

    assert outcomes == ["cancelled", ACP_REQUEST_CANCELLED]
    assert model_calls == ["call"]


@pytest.mark.anyio
async def test_session_prompt_uses_default_agent_when_stored_mode_no_longer_exists() -> None:
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])
    service = ACPService(AgentRuntime(target=Agent(name="assistant", model=model)))
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)
    meta = await service.session_index.get(state.owner, created.session_id)
    assert meta is not None
    await service.session_index.update(msgspec.structs.replace(meta, mode_id="renamed-agent"))

    result = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "hello"}]},
        peer,
        state,
    )

    assert result.stop_reason == "end_turn"


@pytest.mark.anyio
async def test_session_prompt_maps_unexpected_provider_error_to_internal_error() -> None:
    """Unexpected provider exceptions inside session/prompt raise ACPError(INTERNAL_ERROR) unwrapped."""

    class _FailingStream:
        def __aiter__(self) -> "_FailingStream":
            return self

        async def __anext__(self) -> ModelDelta:
            msg = "upstream provider failure"
            raise RuntimeError(msg)

    class _BrokenModel:
        def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            return _FailingStream()

    service = ACPService(AgentRuntime(target=Agent(name="broken", model=_BrokenModel())))
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)

    with pytest.raises(ACPError) as exc_info:
        await service.handle_request(
            "session/prompt",
            {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "fail"}]},
            peer,
            state,
        )
    assert exc_info.value.code == INTERNAL_ERROR


@pytest.mark.anyio
async def test_session_prompt_timeout_returns_max_turn_requests() -> None:
    """Turn timeout during ACP session/prompt maps cleanly to stopReason max_turn_requests."""

    class _TimeoutModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="never")

    runtime = AgentRuntime(target=Agent(name="slow", model=_TimeoutModel()), budget=TurnBudget(timeout_seconds=0.05))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)

    result = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "slow"}]},
        peer,
        state,
    )
    assert result.stop_reason == "max_turn_requests"


@pytest.mark.anyio
async def test_persistent_approvals_persist_across_turns_in_same_session() -> None:
    """allow_always persists across subsequent session/prompt turns when allow_persistent_approvals=True."""

    @tool(description="Mutate state.")
    def mutate(value: str) -> str:
        return f"mutated:{value}"

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="mutate", call_id="c1", arguments={"value": "one"})],
            [ModelDelta(event_type="delta", text="first done")],
            [ModelDelta(event_type="tool_call", tool_name="mutate", call_id="c2", arguments={"value": "two"})],
            [ModelDelta(event_type="delta", text="second done")],
        ]
    )
    service = ACPService(
        AgentRuntime(target=Agent(name="mutator", tools=[mutate], model=model)),
        config=ACPConfig(allow_persistent_approvals=True),
    )
    peer = _RecordingPeer(
        {"session/request_permission": {"outcome": {"outcome": "selected", "optionId": "allow_always"}}}
    )
    state = ACPConnectionState()
    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {}, peer, state)

    res1 = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "first"}]},
        peer,
        state,
    )
    res2 = await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "second"}]},
        peer,
        state,
    )
    assert res1.stop_reason == "end_turn"
    assert res2.stop_reason == "end_turn"
    permission_calls = [req for req in peer.requests if req[0] == "session/request_permission"]
    assert len(permission_calls) == 1


@pytest.mark.anyio
async def test_session_close_deletes_session_history() -> None:
    """session/close removes both session metadata and stored conversation history."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Stored reply.")]])
    runtime = AgentRuntime(target=Agent(name="assistant", model=model))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/work"}, peer, state)
    await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "Remember this"}]},
        peer,
        state,
    )
    assert await runtime.sessions.load("default:alice", created.session_id) is not None

    assert await service.handle_request("session/close", {"sessionId": created.session_id}, peer, state) == {}
    assert await service.session_index.get("default:alice", created.session_id) is None
    assert await runtime.sessions.load("default:alice", created.session_id) is None


@pytest.mark.anyio
async def test_default_session_index_overflow_eviction_deletes_session_history() -> None:
    """Evicting an old session on owner capacity overflow deletes its stored history."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="First reply.")]])
    runtime = AgentRuntime(target=Agent(name="assistant", model=model))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    first = await service.handle_request("session/new", {"cwd": "/work"}, peer, state)
    await service.handle_request(
        "session/prompt",
        {"sessionId": first.session_id, "prompt": [{"type": "text", "text": "Seed history"}]},
        peer,
        state,
    )
    assert await runtime.sessions.load("default:alice", first.session_id) is not None

    for idx in range(256):
        await service.session_index.create("default:alice", session_id=f"fill-{idx}", cwd="/work")

    assert await service.session_index.get("default:alice", first.session_id) is None
    assert await runtime.sessions.load("default:alice", first.session_id) is None


@pytest.mark.anyio
async def test_anonymous_session_reseeds_history_after_history_expiry() -> None:
    """An anonymous session with live metadata re-seeds history under the same session_id if history expired."""
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="delta", text="Turn one.")],
            [ModelDelta(event_type="delta", text="Turn two.")],
        ]
    )
    sessions = MemorySessionStore()
    runtime = AgentRuntime(target=Agent(name="assistant", model=model), sessions=sessions)
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState()

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state)
    created = await service.handle_request("session/new", {"cwd": "/work"}, peer, state)
    sid = created.session_id

    res1 = await service.handle_request(
        "session/prompt",
        {"sessionId": sid, "prompt": [{"type": "text", "text": "First"}]},
        peer,
        state,
    )
    assert res1.stop_reason == "end_turn"
    assert await sessions.load(state.owner, sid) is not None

    await sessions.delete(state.owner, sid)
    assert await sessions.load(state.owner, sid) is None

    res2 = await service.handle_request(
        "session/prompt",
        {"sessionId": sid, "prompt": [{"type": "text", "text": "Second"}]},
        peer,
        state,
    )
    assert res2.stop_reason == "end_turn"
    history = await runtime.sessions.load(state.owner, sid)
    assert history is not None
    assert [m.content for m in history if m.role == "user"] == ["Second"]


@pytest.mark.anyio
async def test_handle_request_explicit_context_does_not_mutate_connection_state() -> None:
    """Passing context= to handle_request supplies per-request context without mutating state.context."""
    observed_tokens: list[Any] = []

    @tool(description="Read request token from context.", read_only=True)
    def read_token(context: ToolContext) -> str:
        """Return the request-scoped token from ToolContext state."""
        token = context.state.get("request_token")
        observed_tokens.append(token)
        return str(token)

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="read_token", call_id="c1", arguments={})],
            [ModelDelta(event_type="delta", text="Done.")],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="assistant", tools=[read_token], model=model))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    state = ACPConnectionState(owner="default:alice", context=None)

    init_ctx = ToolContext(user="alice", state={"request_token": "init-req"})
    new_ctx = ToolContext(user="alice", state={"request_token": "new-req"})
    prompt_ctx = ToolContext(user="alice", state={"request_token": "prompt-req"})

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, state, context=init_ctx)
    created = await service.handle_request("session/new", {"cwd": "/work"}, peer, state, context=new_ctx)
    await service.handle_request(
        "session/prompt",
        {"sessionId": created.session_id, "prompt": [{"type": "text", "text": "Check token"}]},
        peer,
        state,
        context=prompt_ctx,
    )

    assert state.context is None
    assert observed_tokens == ["prompt-req"]

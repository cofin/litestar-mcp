"""Unit tests for ACPService protocol dispatch, session lifecycle, callbacks, and stream translation."""

from collections.abc import AsyncIterator
from typing import Any

import anyio
import pytest
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from litestar_mcp.acp.config import ACPConfig, ACPMCPServerPolicy
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import (
    ACP_PROTOCOL_VERSION,
    ACP_RESOURCE_NOT_FOUND,
    ACP_UNSUPPORTED_PROTOCOL_VERSION,
    ACPError,
    AuthMethod,
    InitializeResult,
    PlanEntry,
    SessionConfigOption,
    SessionListResult,
    SessionNewResult,
    SessionPromptResult,
)
from litestar_mcp.acp.service import ACPConnectionState, ACPService
from litestar_mcp.agent.guards import TurnBudget
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import tool
from litestar_mcp.mcp.skills import Skill, SkillCatalog, SkillFile


class _InMemoryACPTransport:
    """In-memory full-duplex ACPTransport backed by AnyIO memory streams."""

    def __init__(
        self,
        inbound: MemoryObjectReceiveStream[bytes | str | None],
        outbound: MemoryObjectSendStream[bytes],
    ) -> None:
        self._inbound = inbound
        self._outbound = outbound

    async def receive_message(self) -> bytes | str | None:
        try:
            return await self._inbound.receive()
        except anyio.EndOfStream:
            return None

    async def send_message(self, payload: bytes) -> None:
        await self._outbound.send(payload)

    async def close(self) -> None:
        await self._inbound.aclose()
        await self._outbound.aclose()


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


class _InMemorySkillSource:
    """Minimal SkillSource returning a fixed set of skills."""

    def __init__(self, skills: list[Skill]) -> None:
        self._skills = tuple(skills)

    async def list_skills(self, request: Any, /) -> tuple[Skill, ...]:
        del request
        return self._skills

    async def get_skill(self, request: Any, name: str, /) -> Skill | None:
        del request
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    async def read_file(self, request: Any, skill: Skill, file: SkillFile, /) -> bytes:
        del request, skill
        return file.content or b""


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
    transport = _InMemoryACPTransport(c2s_recv, s2c_send)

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
    assert result.agent_capabilities.mcp_capabilities.http is True
    assert result.agent_capabilities.mcp_capabilities.sse is True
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
            _InMemorySkillSource(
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
async def test_session_owner_isolation_and_close() -> None:
    runtime = AgentRuntime(target=Agent(name="assistant", model=MockModelClient()))
    service = ACPService(runtime)
    peer = _RecordingPeer()
    alice = ACPConnectionState(owner="default:alice", context=ToolContext(user="alice"))
    bob = ACPConnectionState(owner="default:bob", context=ToolContext(user="bob"), initialized=True)

    await service.handle_request("initialize", {"protocolVersion": 1}, peer, alice)
    created = await service.handle_request("session/new", {"cwd": "/workspace"}, peer, alice)
    session_id = created.session_id

    cross_owner_calls: list[tuple[str, dict[str, Any]]] = [
        ("session/load", {"sessionId": session_id}),
        ("session/resume", {"sessionId": session_id}),
        ("session/fork", {"sessionId": session_id}),
        ("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "hi"}]}),
        ("session/set_mode", {"sessionId": session_id, "modeId": "assistant"}),
        ("session/close", {"sessionId": session_id}),
    ]
    for method, payload in cross_owner_calls:
        with pytest.raises(ACPError) as foreign_exc:
            await service.handle_request(method, payload, peer, bob)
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
    peer = _RecordingPeer(
        {
            "session/request_permission": {
                "outcome": {"outcome": "selected", "optionId": "allow_once"},
            }
        }
    )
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
async def test_session_set_config_option_and_plan_emission() -> None:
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

    await service.emit_plan(
        peer,
        created.session_id,
        [PlanEntry(content="Inspect files", status="in_progress", priority="high")],
    )
    assert peer.notifications[-1][1]["update"] == {
        "sessionUpdate": "plan",
        "entries": [{"content": "Inspect files", "status": "in_progress", "priority": "high"}],
    }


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

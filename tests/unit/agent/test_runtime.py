"""Unit tests for AgentRuntime producer streaming, budgets, sessions, and cancellation."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import nullcontext
from typing import Any, cast

import anyio
import msgspec
import pytest
from litestar import Litestar

from litestar_mcp.agent.guards import BudgetExceededError, TurnBudget
from litestar_mcp.agent.models import GenerationOptions, GoogleGenAIClient, MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import (
    AgentRuntime,
    HookContext,
    HookSuppress,
    ModelHookRequest,
    RuntimeHook,
    ToolApprovalDecision,
    TurnCancelledError,
    TurnRequest,
    TurnResponse,
)
from litestar_mcp.agent.spec import FINISH_TASK_TOOL_NAME, TRANSFER_TOOL_NAME, Agent, AgentGroup, AgentMessage
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.serialization import encode_json
from litestar_mcp.core.tools import Tool, ToolCall, ToolResult, tool


@tool(description="Calculate square.")
def square(n: int) -> int:
    """Return square of integer."""
    return n * n


@pytest.mark.anyio
async def test_stream_deadline_never_cancels_consumer() -> None:
    """Consumer processing time never counts against the turn deadline."""
    mock_responses = [
        [
            ModelDelta(event_type="delta", text="part 1"),
            ModelDelta(event_type="delta", text="part 2"),
        ]
    ]
    model = MockModelClient(responses=mock_responses)
    agent = Agent(name="fast_bot", model=model)
    runtime = AgentRuntime(target=agent, budget=TurnBudget(timeout_seconds=0.2))

    received_frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(user_message="hi")) as stream:
        async for frame in stream:
            received_frames.append(frame)
            await anyio.sleep(0.15)

    event_types = [f.event_type for f in received_frames]
    assert "complete" in event_types
    assert "error" not in event_types


@pytest.mark.anyio
async def test_model_stall_times_out_with_error_frame() -> None:
    """Model awaiting past timeout triggers BudgetExceededError and error frame."""

    class StallingModelClient:
        """Simulate model hanging indefinitely."""

        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            """Sleep indefinitely to trigger timeout."""
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="never reached")

    agent = Agent(name="stall_bot", model=StallingModelClient())
    runtime = AgentRuntime(target=agent, budget=TurnBudget(timeout_seconds=0.05))

    with pytest.raises(BudgetExceededError, match="Turn timed out"):
        await runtime.run_turn(TurnRequest(user_message="stall"))

    received_frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(user_message="stall")) as stream:
        received_frames.extend([frame async for frame in stream])

    error_frames = [f for f in received_frames if f.event_type == "error"]
    assert len(error_frames) == 1
    assert "Turn timed out" in str(error_frames[0].payload)


@pytest.mark.anyio
async def test_tool_loop_and_frames() -> None:
    """Multi-turn tool loop emits ordered frames with sequential sequence numbers."""
    mock_responses = [
        [
            ModelDelta(event_type="thought", text="Need square"),
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 5}),
        ],
        [
            ModelDelta(event_type="delta", text="The square is 25."),
        ],
    ]
    model = MockModelClient(responses=mock_responses)
    agent = Agent(name="math_bot", tools=[square], model=model)
    runtime = AgentRuntime(target=agent)

    received_frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(turn_id="t1", user_message="What is square of 5?")) as stream:
        received_frames.extend([frame async for frame in stream])

    event_types = [f.event_type for f in received_frames]
    assert event_types == ["session", "thought", "tool_call", "tool_result", "delta", "complete"]
    seqs = [f.seq for f in received_frames]
    assert seqs == [1, 2, 3, 4, 5, 6]


@pytest.mark.anyio
@pytest.mark.parametrize("single_turn", [False, True])
async def test_delegation_emits_agent_transfer(single_turn: bool) -> None:
    """AgentGroup delegation emits agent_transfer frame."""
    coordinator_responses = [
        [
            ModelDelta(
                event_type="tool_call",
                tool_name="transfer_to_agent",
                call_id="trans_1",
                arguments={"target_agent": "specialist", "reason": "Needs expert"},
            ),
        ],
        [
            ModelDelta(event_type="delta", text="Specialist handled the query."),
        ],
    ]
    model = MockModelClient(responses=coordinator_responses)
    coordinator = Agent(name="coordinator", model=model)
    specialist = Agent(name="specialist", model=model, mode="single_turn" if single_turn else "chat")
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])
    runtime = AgentRuntime(target=group)

    received_frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(turn_id="t1", user_message="Help")) as stream:
        received_frames.extend([frame async for frame in stream])

    event_types = [f.event_type for f in received_frames]
    assert "agent_transfer" in event_types
    assert received_frames[-1].payload is not None
    assert received_frames[-1].payload["output"] == "Specialist handled the query."
    transfer_frame = next(f for f in received_frames if f.event_type == "agent_transfer")
    assert transfer_frame.agent_name == "specialist"


@pytest.mark.anyio
async def test_max_tool_calls_budget() -> None:
    """Exceeding max_tool_calls budget raises BudgetExceededError."""
    infinite_tool_responses = [
        [ModelDelta(event_type="tool_call", tool_name="square", call_id=f"c{i}", arguments={"n": i})] for i in range(5)
    ]
    model = MockModelClient(responses=infinite_tool_responses)
    agent = Agent(name="loop_bot", tools=[square], model=model)
    runtime = AgentRuntime(target=agent, budget=TurnBudget(max_turns=5, max_tool_calls=2))

    with pytest.raises(BudgetExceededError, match="max_tool_calls"):
        await runtime.run_turn(TurnRequest(user_message="Loop"))


@pytest.mark.anyio
async def test_compaction_hook_invoked() -> None:
    """Compaction hook is invoked prior to model turns."""
    compacted_calls: list[int] = []

    def compact(msgs: list[AgentMessage]) -> list[AgentMessage]:
        compacted_calls.append(len(msgs))
        return msgs

    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="done")]])
    agent = Agent(name="comp_bot", model=model)
    runtime = AgentRuntime(target=agent, compaction_hook=compact)

    await runtime.run_turn(TurnRequest(user_message="Hello"))
    assert len(compacted_calls) == 1


@pytest.mark.anyio
async def test_concurrent_turns_same_session_serialize() -> None:
    """Concurrent turns for the same session serialize via lock without lost messages."""
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="delta", text="reply 1")],
            [ModelDelta(event_type="delta", text="reply 2")],
        ]
    )
    agent = Agent(name="serial_bot", model=model)
    runtime = AgentRuntime(target=agent)

    ctx = ToolContext(state={"user": "u1", "tenant": "t1"})

    req1 = TurnRequest(session_id="shared_sess", user_message="msg1", context=ctx)
    req2 = TurnRequest(session_id="shared_sess", user_message="msg2", context=ctx)

    _res1, _res2 = await asyncio.gather(
        runtime.run_turn(req1),
        runtime.run_turn(req2),
    )

    history = await runtime.get_history(ctx, "shared_sess")
    assert history is not None
    user_contents = [m.content for m in history if m.role == "user"]
    assistant_contents = [m.content for m in history if m.role == "assistant"]
    assert "msg1" in user_contents
    assert "msg2" in user_contents
    assert "reply 1" in assistant_contents
    assert "reply 2" in assistant_contents


@pytest.mark.anyio
async def test_anonymous_session_id_must_exist() -> None:
    """Anonymous callers cannot pick arbitrary new session IDs."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])
    agent = Agent(name="bot", model=model)
    runtime = AgentRuntime(target=agent)

    req_guess = TurnRequest(session_id="client_guess", user_message="hello")
    res1 = await runtime.run_turn(req_guess)
    assert res1.session_id != "client_guess"

    req_continue = TurnRequest(session_id=res1.session_id, user_message="continuation")
    res2 = await runtime.run_turn(req_continue)
    assert res2.session_id == res1.session_id


@pytest.mark.anyio
async def test_get_history_owner_scoped() -> None:
    """get_history returns messages only when requested with matching owner key."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="secret answer")]])
    agent = Agent(name="bot", model=model)
    runtime = AgentRuntime(target=agent)

    ctx_a = ToolContext(state={"user": "alice", "tenant": "corp"})
    ctx_b = ToolContext(state={"user": "bob", "tenant": "corp"})

    await runtime.run_turn(TurnRequest(session_id="alice_sess", user_message="secret", context=ctx_a))

    history_a = await runtime.get_history(ctx_a, "alice_sess")
    history_b = await runtime.get_history(ctx_b, "alice_sess")
    history_anon = await runtime.get_history(None, "alice_sess")

    assert history_a is not None
    assert len(history_a) == 2
    assert history_b is None
    assert history_anon is None


@pytest.mark.anyio
async def test_open_stream_exit_cancels_producer() -> None:
    """Exiting open_stream context early cancels producer task group."""
    aclose_called = False

    class TrackingModelClient:
        """Model client tracking aclose invocation on early cancellation."""

        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            """Yield one delta and then sleep indefinitely."""
            try:
                yield ModelDelta(event_type="delta", text="first chunk")
                await anyio.sleep(10.0)
            finally:
                nonlocal aclose_called
                aclose_called = True

    agent = Agent(name="cancel_bot", model=TrackingModelClient())
    runtime = AgentRuntime(target=agent)

    async with runtime.open_stream(TurnRequest(user_message="start")) as stream:
        async for frame in stream:
            if frame.event_type == "delta":
                break

    await anyio.sleep(0.05)
    assert aclose_called is True


def test_string_model_clients_cached() -> None:
    """Agent with string model caches GoogleGenAIClient instance."""
    agent = Agent(name="gemini_bot", model="gemini-4-hydrogen")
    runtime = AgentRuntime(target=agent)

    client1 = runtime._resolve_model(agent)
    client2 = runtime._resolve_model(agent)
    assert client1 is client2
    assert isinstance(client1, GoogleGenAIClient)
    assert client1.model == "gemini-4-hydrogen"


def test_runtime_plugin_provides_runtime_dependency() -> None:
    """Registering AgentRuntime as a plugin exposes it as the ``runtime`` dependency."""
    runtime = AgentRuntime(Agent(name="helper", model=MockModelClient(responses=[])))
    app = Litestar(plugins=[runtime])

    assert "runtime" in app.dependencies


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_turns": 0}, "max_turns"),
        ({"max_turns": -1}, "max_turns"),
        ({"max_turns": True}, "max_turns"),
        ({"max_tool_calls": 0}, "max_tool_calls"),
        ({"max_tool_calls": False}, "max_tool_calls"),
        ({"timeout_seconds": 0.0}, "timeout_seconds"),
        ({"timeout_seconds": -5.0}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds"),
        ({"timeout_seconds": float("-inf")}, "timeout_seconds"),
        ({"timeout_seconds": True}, "timeout_seconds"),
    ],
)
def test_turn_budget_rejects_invalid_limits(kwargs: dict[str, Any], match: str) -> None:
    """TurnBudget rejects booleans, non-positive limits, and non-finite timeouts."""
    with pytest.raises(ValueError, match=match):
        TurnBudget(**kwargs)


@pytest.mark.anyio
async def test_specialist_transfer_to_agent_is_ignored() -> None:
    """Only the coordinator may transfer control to another specialist."""
    model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="transfer_to_agent",
                    call_id="t1",
                    arguments={"target_agent": "spec_a", "reason": "initial"},
                ),
            ],
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="transfer_to_agent",
                    call_id="t2",
                    arguments={"target_agent": "spec_b", "reason": "lateral"},
                ),
            ],
            [
                ModelDelta(event_type="delta", text="still spec_a"),
            ],
        ]
    )
    coordinator = Agent(name="coordinator", model=model)
    spec_a = Agent(name="spec_a", model=model)
    spec_b = Agent(name="spec_b", model=model)
    group = AgentGroup(coordinator=coordinator, specialists=[spec_a, spec_b])
    runtime = AgentRuntime(target=group)

    frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(turn_id="t-lat", user_message="route")) as stream:
        frames.extend([frame async for frame in stream])

    transfers = [f.agent_name for f in frames if f.event_type == "agent_transfer"]
    assert transfers == ["spec_a"]
    complete = next(f for f in frames if f.event_type == "complete")
    assert complete.agent_name == "spec_a"


@pytest.mark.anyio
async def test_runtime_sanitizes_unexpected_error_frame_and_suppresses_excess_tool_call_frames() -> None:
    """Unexpected errors emit generic SSE messages while budget errors suppress excess tool_call frames."""

    class ExplodingModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            msg = "secret database password leaked"
            if not kwargs.get("_noop"):
                raise RuntimeError(msg)
            yield ModelDelta(event_type="delta", text="unreachable")

    err_runtime = AgentRuntime(target=Agent(name="boom", model=ExplodingModel()))
    err_frames: list[AgentStreamFrame] = []
    async with err_runtime.open_stream(TurnRequest(user_message="go")) as stream:
        err_frames.extend([frame async for frame in stream])
    error_frame = next(f for f in err_frames if f.event_type == "error")
    assert error_frame.payload == {"error": "Internal agent error"}

    excess_model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 1}),
                ModelDelta(event_type="tool_call", tool_name="square", call_id="c2", arguments={"n": 2}),
                ModelDelta(event_type="tool_call", tool_name="square", call_id="c3", arguments={"n": 3}),
            ]
        ]
    )
    budget_runtime = AgentRuntime(
        target=Agent(name="capped", tools=[square], model=excess_model),
        budget=TurnBudget(max_tool_calls=1),
    )
    budget_frames: list[AgentStreamFrame] = []
    async with budget_runtime.open_stream(TurnRequest(user_message="go")) as stream:
        budget_frames.extend([frame async for frame in stream])
    assert len([f for f in budget_frames if f.event_type == "tool_call"]) == 1
    budget_err_frame = next(f for f in budget_frames if f.event_type == "error")
    assert budget_err_frame.payload is not None
    assert "max_tool_calls=1" in str(budget_err_frame.payload["error"])


@pytest.mark.anyio
async def test_runtime_enforces_deadline_on_compaction_and_closes_span_on_cancel() -> None:
    """Compaction hook obeys turn deadline and cancelled turns still close their span."""

    async def slow_compact(msgs: list[AgentMessage]) -> list[AgentMessage]:
        await anyio.sleep(5.0)
        return msgs

    slow_runtime = AgentRuntime(
        target=Agent(name="bot", model=MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])),
        budget=TurnBudget(timeout_seconds=0.04),
        compaction_hook=slow_compact,
    )
    with pytest.raises(BudgetExceededError, match="Turn timed out"):
        await slow_runtime.run_turn(TurnRequest(user_message="hi"))

    ended_spans: list[Any] = []

    class TrackingSpanManager:
        def start_agent_span(self, **_kwargs: Any) -> object:
            return object()

        def start_tool_span(self, **_kwargs: Any) -> object:
            return object()

        def use(self, _span: Any) -> Any:
            return nullcontext()

        def set_usage(self, *_args: Any) -> None:
            return None

        def end_span(self, span: Any, error: BaseException | None = None) -> None:
            ended_spans.append((span, error))

    class BlockingModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(event_type="delta", text="first")
            await anyio.sleep(10.0)

    cancel_runtime = AgentRuntime(
        target=Agent(name="cancel", model=BlockingModel()),
        span_manager=TrackingSpanManager(),  # type: ignore[arg-type]
    )
    async with cancel_runtime.open_stream(TurnRequest(user_message="hi")) as stream:
        async for frame in stream:
            if frame.event_type == "delta":
                break
    assert len(ended_spans) == 1


@pytest.mark.anyio
async def test_turn_extra_tools_are_callable_without_mutating_agent() -> None:
    """Dynamic extra_tools are callable during a turn without mutating Agent.tool_set."""

    @tool(description="Double an integer.")
    def double(n: int) -> int:
        """Return double of integer."""
        return n * 2

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="double", call_id="c1", arguments={"n": 7})],
            [ModelDelta(event_type="delta", text="Result is 14.")],
        ]
    )
    agent = Agent(name="math_bot", tools=[square], model=model)
    original_tool_set = agent.tool_set
    original_len = len(original_tool_set)
    runtime = AgentRuntime(target=agent)

    response = await runtime.run_turn(TurnRequest(user_message="Double 7", extra_tools=(double,)))

    assert response.output == "Result is 14."
    tool_msgs = [m for m in response.messages if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].tool_results[0].content == 14
    assert tool_msgs[0].tool_results[0].is_error is False
    assert agent.tool_set is original_tool_set
    assert len(agent.tool_set) == original_len


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("extra_names", "match"),
    [
        (["square"], "collides"),
        ([TRANSFER_TOOL_NAME], "reserved"),
        (["dup_tool", "dup_tool"], "collides"),
    ],
)
async def test_turn_extra_tools_rejects_collisions_and_reserved_name(
    extra_names: list[str],
    match: str,
) -> None:
    """extra_tools rejects collisions with existing tools, duplicate names, and transfer_to_agent."""
    stream_called = False

    class GuardedModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            nonlocal stream_called
            stream_called = True
            yield ModelDelta(event_type="delta", text="should not run")

    extra_tools = tuple(tool(name=name, description=f"Dynamic {name}")(lambda: "ok") for name in extra_names)
    agent = Agent(name="math_bot", tools=[square], model=GuardedModelClient())
    runtime = AgentRuntime(target=agent)

    with pytest.raises(ValueError, match=match):
        await runtime.run_turn(TurnRequest(user_message="run", extra_tools=extra_tools))

    assert stream_called is False


@pytest.mark.anyio
async def test_agent_group_extra_tools_rejects_specialist_collision_upfront() -> None:
    """extra_tools collisions against an AgentGroup specialist fail before any model turn runs."""
    stream_called = False

    class GuardedModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            nonlocal stream_called
            stream_called = True
            yield ModelDelta(event_type="delta", text="should not run")

    coordinator = Agent(name="coordinator", model=GuardedModelClient())
    specialist = Agent(name="specialist", tools=[square], model=GuardedModelClient())
    runtime = AgentRuntime(target=AgentGroup(coordinator=coordinator, specialists=[specialist]))
    colliding = (tool(name="square", description="Colliding extra tool")(lambda: "ok"),)

    with pytest.raises(ValueError, match="collides"):
        await runtime.run_turn(TurnRequest(user_message="run", extra_tools=colliding))

    with pytest.raises(ValueError, match="collides"):
        async with runtime.open_stream(TurnRequest(user_message="run", extra_tools=colliding)):
            pass

    assert stream_called is False


@pytest.mark.anyio
async def test_turn_agent_name_selects_group_specialist_and_rejects_unknown() -> None:
    """TurnRequest.agent_name selects a specific AgentGroup specialist and rejects unknown names."""
    seen_instructions: list[str] = []

    class RecordingModelClient:
        def __init__(self, reply: str) -> None:
            self._reply = reply

        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            seen_instructions.append(str(kwargs.get("system_instruction", "")))
            yield ModelDelta(event_type="delta", text=self._reply)

    coordinator = Agent(
        name="coordinator",
        instructions="Coordinator instructions",
        model=RecordingModelClient("from coordinator"),
    )
    specialist = Agent(
        name="specialist",
        instructions="Specialist instructions",
        model=RecordingModelClient("from specialist"),
    )
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])
    runtime = AgentRuntime(target=group)

    response = await runtime.run_turn(TurnRequest(user_message="help", agent_name="specialist"))
    assert response.output == "from specialist"
    assert response.agent_name == "specialist"
    assert seen_instructions == ["Specialist instructions"]

    with pytest.raises(KeyError, match="missing_agent"):
        await runtime.run_turn(TurnRequest(user_message="help", agent_name="missing_agent"))

    single_runtime = AgentRuntime(target=specialist)
    single_ok = await single_runtime.run_turn(TurnRequest(user_message="hi", agent_name="specialist"))
    assert single_ok.agent_name == "specialist"

    with pytest.raises(KeyError, match="other_agent"):
        await single_runtime.run_turn(TurnRequest(user_message="hi", agent_name="other_agent"))


@pytest.mark.anyio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_turn_approval_handler_decisions(decision: ToolApprovalDecision) -> None:
    """approval_handler gates tool execution with approve and reject semantics."""
    executed_args: list[int] = []

    @tool(description="Record and square.")
    def tracked_square(n: int) -> int:
        """Record argument and return square."""
        executed_args.append(n)
        return n * n

    approval_calls: list[tuple[str, str]] = []

    async def handle_approval(tool_obj: Tool, call: ToolCall) -> ToolApprovalDecision:
        approval_calls.append((tool_obj.name, call.call_id))
        return decision

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="tracked_square", call_id="c1", arguments={"n": 4})],
            [ModelDelta(event_type="delta", text="finished")],
        ]
    )
    agent = Agent(name="guarded_bot", tools=[tracked_square], model=model)
    runtime = AgentRuntime(target=agent)
    request = TurnRequest(user_message="square 4", approval_handler=handle_approval)

    response = await runtime.run_turn(request)
    assert response.output == "finished"
    assert approval_calls == [("tracked_square", "c1")]
    tool_msgs = [m for m in response.messages if m.role == "tool"]
    assert len(tool_msgs) == 1
    result = tool_msgs[0].tool_results[0]
    if decision == "approve":
        assert executed_args == [4]
        assert result.is_error is False
        assert result.content == 16
    else:
        assert executed_args == []
        assert result.is_error is True
        assert "rejected" in str(result.content).lower()


@pytest.mark.anyio
async def test_turn_approval_handler_cancel_raises_turn_cancelled() -> None:
    """Returning 'cancel' from approval_handler skips tool execution and raises TurnCancelledError."""
    executed_args: list[int] = []

    @tool(description="Record and square.")
    def tracked_square(n: int) -> int:
        """Record argument and return square."""
        executed_args.append(n)
        return n * n

    approval_calls: list[tuple[str, str]] = []

    async def handle_approval(tool_obj: Tool, call: ToolCall) -> ToolApprovalDecision:
        approval_calls.append((tool_obj.name, call.call_id))
        return "cancel"

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="tracked_square", call_id="c1", arguments={"n": 4})],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="guarded_bot", tools=[tracked_square], model=model))

    with pytest.raises(TurnCancelledError):
        await runtime.run_turn(TurnRequest(user_message="square 4", approval_handler=handle_approval))

    assert executed_args == []
    assert approval_calls == [("tracked_square", "c1")]


@pytest.mark.anyio
async def test_turn_approval_handler_invalid_decision_raises_value_error() -> None:
    """An unrecognized decision from approval_handler raises ValueError without running the tool."""
    executed_args: list[int] = []

    @tool(description="Record and square.")
    def tracked_square(n: int) -> int:
        """Record argument and return square."""
        executed_args.append(n)
        return n * n

    async def handle_approval(_tool_obj: Tool, _call: ToolCall) -> ToolApprovalDecision:
        return cast("ToolApprovalDecision", "maybe")

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="tracked_square", call_id="c1", arguments={"n": 4})],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="guarded_bot", tools=[tracked_square], model=model))

    with pytest.raises(ValueError, match="Invalid approval decision"):
        await runtime.run_turn(TurnRequest(user_message="square 4", approval_handler=handle_approval))

    assert executed_args == []


@pytest.mark.anyio
async def test_turn_approval_handler_preserves_order_for_mixed_and_unknown_tools() -> None:
    """Mixed approve/reject/unknown batches preserve original call order in results and frames."""
    executed_calls: list[int] = []

    @tool(description="Record value.")
    def record_val(n: int) -> int:
        """Record integer and return it."""
        executed_calls.append(n)
        return n

    async def handle_approval(_tool_obj: Tool, call: ToolCall) -> ToolApprovalDecision:
        return "reject" if call.call_id == "c1" else "approve"

    model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="tool_call", tool_name="record_val", call_id="c1", arguments={"n": 1}),
                ModelDelta(event_type="tool_call", tool_name="unknown_tool", call_id="c2", arguments={}),
                ModelDelta(event_type="tool_call", tool_name="record_val", call_id="c3", arguments={"n": 3}),
            ],
            [ModelDelta(event_type="delta", text="done")],
        ]
    )
    agent = Agent(name="batch_bot", tools=[record_val], model=model)
    runtime = AgentRuntime(target=agent)

    frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(user_message="batch", approval_handler=handle_approval)) as stream:
        frames.extend([frame async for frame in stream])

    tool_result_frames = [f for f in frames if f.event_type == "tool_result"]
    assert [f.call_id for f in tool_result_frames] == ["c1", "c2", "c3"]
    assert tool_result_frames[0].payload is not None
    assert tool_result_frames[0].payload["is_error"] is True
    assert tool_result_frames[1].payload is not None
    assert tool_result_frames[1].payload["is_error"] is True
    assert tool_result_frames[2].payload is not None
    assert tool_result_frames[2].payload["is_error"] is False
    assert tool_result_frames[2].payload["content"] == 3
    assert executed_calls == [3]


@pytest.mark.anyio
async def test_turn_cooperative_cancellation_aborts_streaming_turn() -> None:
    """Setting cancel_event aborts a stalled stream promptly, emits no error frame, and releases session lock."""
    started = anyio.Event()
    ended_spans: list[tuple[Any, BaseException | None]] = []

    class TrackingSpanManager:
        def start_agent_span(self, **_kwargs: Any) -> object:
            return object()

        def start_tool_span(self, **_kwargs: Any) -> object:
            return object()

        def use(self, _span: Any) -> Any:
            return nullcontext()

        def set_usage(self, *_args: Any) -> None:
            return None

        def end_span(self, span: Any, error: BaseException | None = None) -> None:
            ended_spans.append((span, error))

    class SlowModelClient:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            self.calls += 1
            if self.calls == 1:
                yield ModelDelta(event_type="delta", text="partial")
                started.set()
                await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="recovered")

    model = SlowModelClient()
    agent = Agent(name="slow_bot", model=model)
    runtime = AgentRuntime(
        target=agent,
        span_manager=cast("Any", TrackingSpanManager()),
    )
    ctx = ToolContext(state={"user": "alice", "tenant": "acme"})
    cancel_event = anyio.Event()

    async def trigger_cancel() -> None:
        await started.wait()
        cancel_event.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(trigger_cancel)
        with pytest.raises(TurnCancelledError):
            await runtime.run_turn(
                TurnRequest(
                    session_id="s-cancel",
                    user_message="long task",
                    context=ctx,
                    cancel_event=cancel_event,
                )
            )

    assert len(ended_spans) == 1
    assert ended_spans[0][1] is None
    assert await runtime.get_history(ctx, "s-cancel") is None

    follow_up = await runtime.run_turn(TurnRequest(session_id="s-cancel", user_message="follow up", context=ctx))
    assert follow_up.output == "recovered"


@pytest.mark.anyio
async def test_open_stream_pre_cancelled_skips_model_and_emits_no_error() -> None:
    """Passing an already-set cancel_event to open_stream skips model execution and emits no error frame."""
    calls = 0

    class CountingModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            nonlocal calls
            calls += 1
            yield ModelDelta(event_type="delta", text="unreachable")

    runtime = AgentRuntime(target=Agent(name="bot", model=CountingModelClient()))
    pre_cancelled = anyio.Event()
    pre_cancelled.set()
    stream_frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(user_message="skip", cancel_event=pre_cancelled)) as stream:
        stream_frames.extend([frame async for frame in stream])
    assert calls == 0
    assert not any(f.event_type == "error" for f in stream_frames)


@pytest.mark.anyio
async def test_turn_timeout_with_cancel_event_raises_budget_exceeded_not_exception_group() -> None:
    """Turn timeout with an unset cancel_event raises BudgetExceededError unwrapped and emits timeout frame."""

    class HangingModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            del kwargs
            await anyio.sleep(10.0)
            yield ModelDelta(event_type="delta", text="never")

    agent = Agent(name="timeout_bot", model=HangingModelClient())
    runtime = AgentRuntime(target=agent, budget=TurnBudget(timeout_seconds=0.05))
    cancel_event = anyio.Event()

    with pytest.raises(BudgetExceededError, match="timed out"):
        await runtime.run_turn(TurnRequest(user_message="hang", cancel_event=cancel_event))

    frames: list[AgentStreamFrame] = []
    async with runtime.open_stream(TurnRequest(user_message="hang", cancel_event=anyio.Event())) as stream:
        frames.extend([frame async for frame in stream])
    error_frames = [f for f in frames if f.event_type == "error"]
    assert len(error_frames) == 1
    assert error_frames[0].payload is not None
    assert "timed out" in str(error_frames[0].payload["error"])


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_phase", ["approval", "tool_execution"])
async def test_turn_cooperative_cancellation_interrupts_approval_and_tool_execution(cancel_phase: str) -> None:
    """Setting cancel_event interrupts a blocked approval_handler or long-running tool promptly."""
    entered = anyio.Event()
    cancel_event = anyio.Event()

    @tool(description="Slow tool.")
    async def slow_tool() -> str:
        """Block until cancelled."""
        if cancel_phase == "tool_execution":
            entered.set()
            await anyio.sleep(10.0)
        return "done"

    async def blocking_approval(_tool_obj: Tool, _call: ToolCall) -> ToolApprovalDecision:
        if cancel_phase == "approval":
            entered.set()
            await anyio.sleep(10.0)
        return "approve"

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="slow_tool", call_id="c1", arguments={})],
            [ModelDelta(event_type="delta", text="should not reach")],
        ]
    )
    agent = Agent(name="cancel_tool_bot", tools=[slow_tool], model=model)
    runtime = AgentRuntime(target=agent)

    async def trigger_cancel() -> None:
        await entered.wait()
        cancel_event.set()

    with anyio.fail_after(2.0):
        async with anyio.create_task_group() as tg:
            tg.start_soon(trigger_cancel)
            with pytest.raises(TurnCancelledError):
                await runtime.run_turn(
                    TurnRequest(
                        user_message="run slow tool",
                        approval_handler=blocking_approval,
                        cancel_event=cancel_event,
                    )
                )


@pytest.mark.anyio
async def test_open_stream_rejects_unknown_agent_name_immediately() -> None:
    """open_stream and stream raise KeyError immediately for an unknown TurnRequest.agent_name."""
    agent = Agent(name="known_bot", model=MockModelClient())
    runtime = AgentRuntime(target=agent)

    with pytest.raises(KeyError, match="missing_bot"):
        async with runtime.open_stream(TurnRequest(user_message="hi", agent_name="missing_bot")):
            pass

    with pytest.raises(KeyError, match="missing_bot"):
        _ = [frame async for frame in runtime.stream(TurnRequest(user_message="hi", agent_name="missing_bot"))]


class _StructuredTaskOutput(msgspec.Struct):
    """Structured output model used by task-mode validation tests."""

    answer: int
    summary: str


@pytest.mark.anyio
@pytest.mark.parametrize("dynamic_context_handled", [False, True])
async def test_runtime_hook_lifecycle_ordering_and_dynamic_context(dynamic_context_handled: bool) -> None:
    """RuntimeHook callbacks execute in order around compaction, model, tool, and run boundaries."""
    events: list[str] = []
    seen_system_instructions: list[str | None] = []

    class RecordingModelClient:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Tool],
            options: GenerationOptions | None = None,
        ) -> AsyncIterator[ModelDelta]:
            del messages, tools, options
            seen_system_instructions.append(system_instruction)
            self.calls += 1
            if self.calls == 1:
                yield ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 3})
                return
            yield ModelDelta(event_type="delta", text="secret answer 9")

    def legacy_compaction(msgs: list[AgentMessage]) -> list[AgentMessage]:
        events.append("compaction")
        return msgs

    class RuntimeLifecycleHook(RuntimeHook):
        def before_run(self, ctx: HookContext) -> None:
            events.append(f"runtime:before_run:{len(ctx.messages)}")

        async def before_model(self, ctx: HookContext, request: ModelHookRequest) -> ModelHookRequest | None:
            events.append(f"runtime:before_model:{request.system_instruction}")
            if dynamic_context_handled:
                ctx.state["dynamic_context_handled"] = True
            return None

        def after_model(
            self,
            ctx: HookContext,
            messages: list[AgentMessage],
            tool_calls: list[ToolCall],
            text: str,
        ) -> str | None:
            del ctx, messages, tool_calls
            events.append("runtime:after_model")
            return text.replace("secret", "[REDACTED]") if "secret" in text else None

        def before_tool(
            self,
            ctx: HookContext,
            call: ToolCall,
            tool: Tool | None,
        ) -> ToolCall | ToolResult | None:
            del ctx, tool
            events.append(f"runtime:before_tool:{call.name}")
            return None

        async def after_tool(
            self,
            ctx: HookContext,
            call: ToolCall,
            result: ToolResult,
        ) -> ToolResult | None:
            del ctx
            events.append(f"runtime:after_tool:{call.name}:{result.content}")
            return None

        def after_run(self, ctx: HookContext, response: TurnResponse) -> None:
            del ctx
            events.append(f"runtime:after_run:{response.output}")

    class PartialTurnHook:
        def before_model(self, ctx: HookContext, request: ModelHookRequest) -> ModelHookRequest | None:
            del ctx, request
            events.append("turn:before_model")
            return None

    agent = Agent(name="hook_bot", instructions="Base rules", tools=[square], model=RecordingModelClient())
    runtime = AgentRuntime(
        target=agent,
        compaction_hook=legacy_compaction,
        hooks=[RuntimeLifecycleHook()],
    )
    response = await runtime.run_turn(
        TurnRequest(
            user_message="compute",
            dynamic_context="DYNAMIC_CTX",
            hooks=(cast("RuntimeHook", PartialTurnHook()),),
        )
    )

    assert response.output == "[REDACTED] answer 9"
    assert response.messages[-1].content == "[REDACTED] answer 9"
    assert events == [
        "runtime:before_run:1",
        "compaction",
        "runtime:before_model:Base rules",
        "turn:before_model",
        "runtime:after_model",
        "runtime:before_tool:square",
        "runtime:after_tool:square:9",
        "compaction",
        "runtime:before_model:Base rules",
        "turn:before_model",
        "runtime:after_model",
        "runtime:after_run:[REDACTED] answer 9",
    ]
    expected_sys = "Base rules" if dynamic_context_handled else "DYNAMIC_CTX\n\nBase rules"
    assert seen_system_instructions == [expected_sys, expected_sys]


@pytest.mark.anyio
@pytest.mark.parametrize("hook_action", ["short_circuit", "rewrite"])
async def test_runtime_hook_before_tool_short_circuit_and_rewrite(hook_action: str) -> None:
    """before_tool can short-circuit execution with a ToolResult or rewrite ToolCall arguments."""
    executed_inputs: list[int] = []
    after_tool_contents: list[Any] = []

    @tool(description="Track square input.")
    def tracked_square(n: int) -> int:
        """Record input and return square."""
        executed_inputs.append(n)
        return n * n

    class ToolHook(RuntimeHook):
        def before_tool(
            self,
            ctx: HookContext,
            call: ToolCall,
            tool: Tool | None,
        ) -> ToolCall | ToolResult | None:
            del ctx, tool
            if hook_action == "short_circuit":
                return ToolResult(call_id=call.call_id, name=call.name, content="cached-99", is_error=False)
            return ToolCall(name=call.name, call_id=call.call_id, arguments={"n": 6})

        def after_tool(self, ctx: HookContext, call: ToolCall, result: ToolResult) -> ToolResult | None:
            del ctx, call
            after_tool_contents.append(result.content)
            return None

    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="tracked_square", call_id="c1", arguments={"n": 2})],
            [ModelDelta(event_type="delta", text="done")],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="bot", tools=[tracked_square], model=model), hooks=[ToolHook()])
    response = await runtime.run_turn(TurnRequest(user_message="go"))

    assert response.output == "done"
    if hook_action == "short_circuit":
        assert executed_inputs == []
        assert after_tool_contents == ["cached-99"]
    else:
        assert executed_inputs == [6]
        assert after_tool_contents == [36]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["transform", "suppress", "sequence_flush"])
async def test_runtime_hook_on_event_modes(mode: str) -> None:
    """on_event supports transforming frames, suppressing frames, and expanding frame sequences."""
    downstream_seen: list[str] = []

    class PrimaryEventHook(RuntimeHook):
        def on_event(
            self,
            ctx: HookContext,
            frame: AgentStreamFrame,
        ) -> Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None:
            if mode == "transform" and frame.event_type == "delta":
                return msgspec.structs.replace(frame, text="CLEAN")
            if mode == "suppress" and frame.event_type == "delta":
                return HookSuppress()
            if mode == "sequence_flush":
                if frame.event_type == "delta":
                    ctx.state["buf"] = str(ctx.state.get("buf", "")) + (frame.text or "")
                    return HookSuppress()
                if frame.event_type == "complete" and ctx.state.get("buf"):
                    flushed = AgentStreamFrame(
                        event_type="delta",
                        turn_id=frame.turn_id,
                        agent_name=frame.agent_name,
                        text=f"FLUSHED:{ctx.state['buf']}",
                    )
                    return [flushed, frame]
            return None

    class DownstreamObserverHook(RuntimeHook):
        def on_event(self, ctx: HookContext, frame: AgentStreamFrame) -> None:
            del ctx
            downstream_seen.append(f"{frame.event_type}:{frame.text or ''}")

    model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text="raw"),
                ModelDelta(event_type="delta", text="-tail"),
            ]
        ]
    )
    runtime = AgentRuntime(
        target=Agent(name="stream_bot", model=model),
        hooks=[PrimaryEventHook(), DownstreamObserverHook()],
    )
    frames = [frame async for frame in runtime.stream(TurnRequest(user_message="hi"))]

    assert [f.seq for f in frames] == list(range(1, len(frames) + 1))
    if mode == "transform":
        assert [f.text for f in frames if f.event_type == "delta"] == ["CLEAN", "CLEAN"]
        assert downstream_seen == ["session:", "delta:CLEAN", "delta:CLEAN", "complete:"]
    elif mode == "suppress":
        assert [f.event_type for f in frames] == ["session", "complete"]
        assert downstream_seen == ["session:", "complete:"]
    else:
        assert [f.event_type for f in frames] == ["session", "delta", "complete"]
        assert frames[1].text == "FLUSHED:raw-tail"
        assert downstream_seen == ["session:", "delta:FLUSHED:raw-tail", "complete:"]


@pytest.mark.anyio
@pytest.mark.parametrize("error_kind", ["model_error", "tool_error"])
async def test_runtime_hook_error_callbacks(monkeypatch: pytest.MonkeyPatch, error_kind: str) -> None:
    """on_model_error maps model failures and on_tool_error recovers from uncaught tool failures."""

    class FailingModelClient:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            msg = "raw model failure"
            if kwargs:
                raise RuntimeError(msg)
            yield ModelDelta(event_type="delta", text="unreachable")

    class ErrorHandlingHook(RuntimeHook):
        def on_model_error(self, ctx: HookContext, error: BaseException) -> BaseException | None:
            del ctx
            return ValueError(f"mapped:{error}")

        def on_tool_error(self, ctx: HookContext, call: ToolCall, error: BaseException) -> ToolResult | None:
            del ctx
            return ToolResult(call_id=call.call_id, name=call.name, content={"recovered": str(error)}, is_error=False)

    if error_kind == "model_error":
        runtime = AgentRuntime(target=Agent(name="err_bot", model=FailingModelClient()), hooks=[ErrorHandlingHook()])
        with pytest.raises(ValueError, match="mapped:raw model failure"):
            await runtime.run_turn(TurnRequest(user_message="fail"))
        return

    async def boom_execute_tool_calls(*args: Any, **kwargs: Any) -> list[ToolResult]:
        del args, kwargs
        msg = "uncaught tool transport crash"
        raise RuntimeError(msg)

    monkeypatch.setattr("litestar_mcp.agent.runtime.execute_tool_calls", boom_execute_tool_calls)
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 2})],
            [ModelDelta(event_type="delta", text="recovered ok")],
        ]
    )
    runtime = AgentRuntime(target=Agent(name="tool_err_bot", tools=[square], model=model), hooks=[ErrorHandlingHook()])
    response = await runtime.run_turn(TurnRequest(user_message="recover"))
    assert response.output == "recovered ok"
    tool_msgs = [m for m in response.messages if m.role == "tool"]
    assert tool_msgs[0].tool_results[0].content == {"recovered": "uncaught tool transport crash"}


@pytest.mark.anyio
async def test_agent_mode_single_turn_stops_after_one_model_step() -> None:
    """Agent(mode='single_turn') executes returned tool calls once and exits without a second model call."""
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 7})],
            [ModelDelta(event_type="delta", text="should never execute")],
        ]
    )
    agent = Agent(name="one_shot", mode="single_turn", tools=[square], model=model)
    runtime = AgentRuntime(target=agent)

    response = await runtime.run_turn(TurnRequest(user_message="square 7"))
    assert len(model.call_history) == 1
    assert response.output == ""
    assert [m.role for m in response.messages] == ["user", "assistant", "tool"]
    assert response.messages[-1].tool_results[0].content == 49


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scenario", "expected_output"),
    [
        ("str_result", "completed task string"),
        ("struct_result", encode_json(_StructuredTaskOutput(answer=42, summary="ok")).decode("utf-8")),
        ("delta_and_finish", "Streamed summary"),
        ("never_finished", None),
    ],
)
async def test_agent_mode_task_completion_and_budget_failure(
    scenario: str,
    expected_output: str | None,
) -> None:
    """Agent(mode='task') nudges until finish_task succeeds, populates output, or fails BudgetExceededError."""
    if scenario == "str_result":
        responses = [
            [],
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name=FINISH_TASK_TOOL_NAME,
                    call_id="f1",
                    arguments={"result": "completed task string"},
                )
            ],
        ]
        agent = Agent(name="task_bot", mode="task", model=MockModelClient(responses=responses))
    elif scenario == "struct_result":
        responses = [
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name=FINISH_TASK_TOOL_NAME,
                    call_id="f1",
                    arguments={"answer": 42, "summary": "ok"},
                )
            ],
        ]
        agent = Agent(
            name="struct_task_bot",
            mode="task",
            output_schema=_StructuredTaskOutput,
            model=MockModelClient(responses=responses),
        )
    elif scenario == "delta_and_finish":
        responses = [
            [
                ModelDelta(event_type="delta", text="Streamed summary"),
                ModelDelta(
                    event_type="tool_call",
                    tool_name=FINISH_TASK_TOOL_NAME,
                    call_id="f1",
                    arguments={"result": "ignored"},
                ),
            ],
        ]
        agent = Agent(name="delta_task_bot", mode="task", model=MockModelClient(responses=responses))
    else:
        responses = [
            [ModelDelta(event_type="delta", text="still thinking")],
            [ModelDelta(event_type="delta", text="still no tool")],
        ]
        agent = Agent(name="unfin_bot", mode="task", model=MockModelClient(responses=responses))

    runtime = AgentRuntime(target=agent, budget=TurnBudget(max_turns=2))
    if expected_output is None:
        with pytest.raises(BudgetExceededError, match="max_turns=2"):
            await runtime.run_turn(TurnRequest(user_message="do task"))
        return

    response = await runtime.run_turn(TurnRequest(user_message="do task"))
    assert response.output == expected_output


@pytest.mark.anyio
@pytest.mark.parametrize("client_kind", ["four_kwarg_turn_override", "four_kwarg_agent_default", "three_kwarg_compat"])
async def test_generation_options_forwarding_and_three_kwarg_compatibility(client_kind: str) -> None:
    """AgentRuntime forwards effective GenerationOptions to 4-kwarg clients while preserving 3-kwarg clients."""
    agent_opts = GenerationOptions(temperature=0.2, max_tokens=100)
    turn_opts = GenerationOptions(temperature=0.8, max_tokens=250)

    if client_kind == "three_kwarg_compat":
        seen_kwargs: list[dict[str, Any]] = []

        class LegacyThreeKwargClient:
            async def stream_turn(
                self,
                *,
                system_instruction: str | None,
                messages: Sequence[AgentMessage],
                tools: Sequence[Tool],
            ) -> AsyncIterator[ModelDelta]:
                seen_kwargs.append(
                    {"system_instruction": system_instruction, "messages": list(messages), "tools": list(tools)}
                )
                yield ModelDelta(event_type="delta", text="legacy ok")

        agent = Agent(name="legacy_bot", model=LegacyThreeKwargClient(), generation_options=agent_opts)
        runtime = AgentRuntime(target=agent)
        response = await runtime.run_turn(TurnRequest(user_message="hi", generation_options=turn_opts))
        assert response.output == "legacy ok"
        assert len(seen_kwargs) == 1
        return

    mock_client = MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])
    agent = Agent(name="opts_bot", model=mock_client, generation_options=agent_opts)
    runtime = AgentRuntime(target=agent)
    req_opts = turn_opts if client_kind == "four_kwarg_turn_override" else None
    response = await runtime.run_turn(TurnRequest(user_message="hi", generation_options=req_opts))
    assert response.output == "ok"
    expected = turn_opts if client_kind == "four_kwarg_turn_override" else agent_opts
    assert mock_client.call_history[0]["options"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["agent", "turn"])
async def test_deferred_service_tier_fails_closed_with_streaming(source: str) -> None:
    """AgentRuntime.stream and open_stream fail closed with ValueError for service_tier='deferred'."""
    deferred_opts = GenerationOptions(service_tier="deferred")
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="non-streaming ok")]])
    agent = Agent(
        name="deferred_bot",
        model=model,
        generation_options=deferred_opts if source == "agent" else None,
    )
    runtime = AgentRuntime(target=agent)
    turn_req = TurnRequest(
        user_message="hi",
        generation_options=deferred_opts if source == "turn" else None,
    )

    with pytest.raises(ValueError, match="deferred"):
        async with runtime.open_stream(turn_req):
            pass

    with pytest.raises(ValueError, match="deferred"):
        _ = [frame async for frame in runtime.stream(turn_req)]

    assert model.call_history == []

    response = await runtime.run_turn(turn_req)
    assert response.output == "non-streaming ok"
    assert model.call_history[0]["options"] == GenerationOptions(service_tier="deferred", stream=False)
    assert deferred_opts.stream is None


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_mode", ["approval_cancel", "pre_exec_cancel", "mid_batch_cancel"])
async def test_cancelled_tool_batch_sealing(cancel_mode: str) -> None:
    """Mid-batch TurnCancelledError seals unresolved ToolCalls and persists history under a shielded scope."""
    ctx = ToolContext(state={"user": "alice", "tenant": "acme"})
    cancel_event = anyio.Event()
    fast_done = anyio.Event()

    @tool(description="Fast tool.")
    async def fast_tool(n: int) -> int:
        """Return square quickly and signal completion."""
        fast_done.set()
        return n * n

    @tool(description="Slow tool.")
    async def slow_tool() -> str:
        """Block until cancelled."""
        await fast_done.wait()
        cancel_event.set()
        await anyio.sleep(10.0)
        return "unreachable"

    async def handle_approval(_tool_obj: Tool, call: ToolCall) -> ToolApprovalDecision:
        if call.call_id == "c1":
            return "reject"
        return "cancel"

    if cancel_mode == "approval_cancel":
        calls = [
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 2}),
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c2", arguments={"n": 3}),
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c3", arguments={"n": 4}),
        ]
        turn_req = TurnRequest(session_id="s-seal", user_message="batch", context=ctx, approval_handler=handle_approval)
    elif cancel_mode == "pre_exec_cancel":
        calls = [
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c1", arguments={"n": 2}),
            ModelDelta(event_type="tool_call", tool_name="square", call_id="c2", arguments={"n": 3}),
        ]

        class PreExecCancelHook(RuntimeHook):
            def after_model(
                self,
                ctx: HookContext,
                messages: list[AgentMessage],
                tool_calls: list[ToolCall],
                text: str,
            ) -> str | None:
                del ctx, messages, tool_calls, text
                cancel_event.set()
                return None

        turn_req = TurnRequest(
            session_id="s-seal",
            user_message="batch",
            context=ctx,
            cancel_event=cancel_event,
            hooks=(PreExecCancelHook(),),
        )
    else:
        calls = [
            ModelDelta(event_type="tool_call", tool_name="fast_tool", call_id="c1", arguments={"n": 4}),
            ModelDelta(event_type="tool_call", tool_name="slow_tool", call_id="c2", arguments={}),
        ]
        turn_req = TurnRequest(session_id="s-seal", user_message="batch", context=ctx, cancel_event=cancel_event)

    model = MockModelClient(responses=[calls])
    agent = Agent(name="seal_bot", tools=[square, fast_tool, slow_tool], model=model)
    runtime = AgentRuntime(target=agent)

    with pytest.raises(TurnCancelledError):
        await runtime.run_turn(turn_req)

    history = await runtime.get_history(ctx, "s-seal")
    assert history is not None
    assert [m.role for m in history] == ["user", "assistant", "tool"]
    tool_results = history[-1].tool_results
    assert [r.call_id for r in tool_results] == [d.call_id for d in calls]
    if cancel_mode == "approval_cancel":
        assert tool_results[0].is_error is True
        assert "rejected" in str(tool_results[0].content).lower()
        assert tool_results[1].content == {"error": "Tool call cancelled"}
        assert tool_results[2].content == {"error": "Tool call cancelled"}
    elif cancel_mode == "pre_exec_cancel":
        assert tool_results[0].content == {"error": "Tool call cancelled"}
        assert tool_results[1].content == {"error": "Tool call cancelled"}
    else:
        assert tool_results[0].is_error is False
        assert tool_results[0].content == 16
        assert tool_results[1].is_error is True
        assert tool_results[1].content == {"error": "Tool call cancelled"}


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["after_model", "after_run", "on_event"])
async def test_hook_timeout_never_reports_success(phase: str) -> None:
    async def stall(*args: Any) -> None:
        await anyio.sleep_forever()

    class SlowHook(RuntimeHook):
        pass

    hook = SlowHook()
    setattr(hook, phase, stall)
    runtime = AgentRuntime(
        Agent(name="bot", model=MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])),
        budget=TurnBudget(timeout_seconds=0.05),
        hooks=[hook],
    )
    send, receive = anyio.create_memory_object_stream[AgentStreamFrame](8)
    async with send, receive:
        with anyio.fail_after(2), pytest.raises(BudgetExceededError):
            await runtime.produce(TurnRequest(user_message="hello"), send)
        await send.aclose()
        events = [frame.event_type async for frame in receive]
        assert events[-1] == "error"
        assert "complete" not in events

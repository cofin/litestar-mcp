"""Unit tests for DynamicWorkflow and WorkflowEngine."""

from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from litestar_mcp.agent.guards import TurnBudget
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import Agent, AgentMessage
from litestar_mcp.agent.workflow import (
    DynamicWorkflow,
    StepResult,
    WorkflowContext,
    WorkflowEngine,
    WorkflowNode,
    run_workflow_node,
    should_skip,
)


@pytest.mark.anyio
async def test_dynamic_workflow_linear_and_branching() -> None:
    """DynamicWorkflow runs nodes in dependency order and aggregates state."""
    wf = DynamicWorkflow(name="pipeline")

    async def step_a(state: dict[str, Any]) -> int:
        val = state.get("input", 0)
        return int(val) + 10

    async def step_b1(state: dict[str, Any]) -> int:
        return int(state["step_a"]) * 2

    async def step_b2(state: dict[str, Any]) -> int:
        return int(state["step_a"]) + 5

    async def step_c(state: dict[str, Any]) -> int:
        return int(state["step_b1"]) + int(state["step_b2"])

    wf.add_node("step_a", handler=step_a)
    wf.add_node("step_b1", handler=step_b1, depends_on=["step_a"])
    wf.add_node("step_b2", handler=step_b2, depends_on=["step_a"])
    wf.add_node("step_c", handler=step_c, depends_on=["step_b1", "step_b2"])

    engine = WorkflowEngine()
    final_state = await engine.run(wf, initial_state={"input": 5})

    assert final_state["step_a"] == 15
    assert final_state["step_b1"] == 30
    assert final_state["step_b2"] == 20
    assert final_state["step_c"] == 50


@pytest.mark.anyio
async def test_workflow_passes_upstream_output_and_isolates_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Downstream agent receives joined upstream outputs and isolated session IDs."""
    captured_messages: list[str] = []
    captured_sessions: list[str] = []

    class CapturingModel(MockModelClient):
        """Capturing model for testing."""

        def __init__(self) -> None:
            super().__init__(responses=[])

        async def stream_turn(
            self,
            *,
            system_instruction: str | None = None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Any] = (),
        ) -> AsyncIterator[ModelDelta]:
            """Yield response delta and record call parameters."""
            last_msg = messages[-1].content if messages else ""
            captured_messages.append(last_msg)
            yield ModelDelta(event_type="delta", text=f"Answer to: {last_msg}")

    original_run_turn = AgentRuntime.run_turn

    async def capturing_run_turn(runtime_self: AgentRuntime, turn: TurnRequest) -> Any:
        if turn.session_id:
            captured_sessions.append(turn.session_id)
        return await original_run_turn(runtime_self, turn)

    monkeypatch.setattr(AgentRuntime, "run_turn", capturing_run_turn)

    agent_a = Agent(name="agent_a", model=CapturingModel())
    agent_b = Agent(name="agent_b", model=CapturingModel())

    wf = DynamicWorkflow(name="handoff")
    wf.add_node("node_a", agent=agent_a)
    wf.add_node("node_b", agent=agent_b, depends_on=["node_a"])

    engine = WorkflowEngine()
    ctx = await engine.execute_run(wf, initial_state={"input": "Initial query"})

    assert "Answer to: Initial query" in str(ctx.node_outputs["node_a"])
    assert "Answer to: Initial query" in str(ctx.node_outputs["node_b"])
    assert "node_a" in str(captured_sessions[0])
    assert "node_b" in str(captured_sessions[1])


@pytest.mark.anyio
async def test_workflow_execute_run_skip_condition_and_cycle_error() -> None:
    """WorkflowEngine handles condition skips and detects circular dependencies."""
    wf = DynamicWorkflow(name="agent_dag")
    wf.add_node("root", handler=lambda _ctx: "root_data")
    wf.add_node(
        WorkflowNode(
            name="skipped_branch",
            handler=lambda _ctx: "should not run",
            depends_on=["root"],
            condition=lambda _ctx: False,
        )
    )

    engine = WorkflowEngine()
    ctx = await engine.execute_run(wf, initial_state={"input": "Summarize"})
    assert isinstance(ctx, WorkflowContext)
    assert ctx.node_outputs["root"] == "root_data"
    assert ctx.node_outputs["skipped_branch"] is None
    assert ctx.step_results["skipped_branch"].status == "skipped"

    cyclic = DynamicWorkflow(name="cyclic")
    cyclic.add_node("n1", handler=lambda _s: 1, depends_on=["n2"])
    cyclic.add_node("n2", handler=lambda _s: 2, depends_on=["n1"])
    with pytest.raises(RuntimeError, match="circular or unresolved"):
        await engine.execute_run(cyclic)


@pytest.mark.anyio
async def test_run_workflow_node_handler_and_agent() -> None:
    """run_workflow_node executes handlers and agents; should_skip enforces conditions."""
    ctx = WorkflowContext(run_id="run-node-test", state={"input": "Hello agent"})

    sync_node = WorkflowNode(name="sync_step", handler=lambda c: f"sync:{c.state['input']}")
    sync_out = await run_workflow_node(sync_node, ctx)
    assert sync_out == "sync:Hello agent"

    async def _async_handler(c: WorkflowContext) -> str:
        return f"async:{c.state['input']}"

    async_node = WorkflowNode(name="async_step", handler=_async_handler)
    async_out = await run_workflow_node(async_node, ctx)
    assert async_out == "async:Hello agent"

    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="agent response")]])
    agent = Agent(name="helper", model=model)
    agent_node = WorkflowNode(name="agent_step", agent=agent)

    agent_out = await run_workflow_node(agent_node, ctx)
    assert agent_out == "agent response"

    empty_node = WorkflowNode(name="empty_step")
    with pytest.raises(RuntimeError, match="no executable target"):
        await run_workflow_node(empty_node, ctx)

    cond_false_node = WorkflowNode(name="cond_step", condition=lambda _c: False)
    assert should_skip(cond_false_node, ctx) is True

    cond_true_node = WorkflowNode(name="cond_step", condition=lambda _c: True)
    assert should_skip(cond_true_node, ctx) is False

    dep_node = WorkflowNode(name="dep_step", depends_on=["failed_dep"])
    assert should_skip(dep_node, ctx) is False
    ctx.step_results["failed_dep"] = StepResult(node_name="failed_dep", output=None, status="failed")
    assert should_skip(dep_node, ctx) is True
    ctx.step_results["failed_dep"] = StepResult(node_name="failed_dep", output="ok", status="completed")
    assert should_skip(dep_node, ctx) is False


@pytest.mark.anyio
async def test_workflow_engine_records_error_on_failed_step() -> None:
    """WorkflowEngine.execute_run records formatted exception message on failed StepResult."""
    captured_contexts: list[WorkflowContext] = []

    def failing_step(ctx: WorkflowContext) -> str:
        captured_contexts.append(ctx)
        msg = "database offline"
        raise RuntimeError(msg)

    wf = DynamicWorkflow("fail-wf").add_node("step_a", handler=failing_step)
    engine = WorkflowEngine()
    with pytest.raises(Exception, match=r"unhandled errors|database offline"):
        await engine.execute_run(wf)

    assert len(captured_contexts) == 1
    step_result = captured_contexts[0].step_results["step_a"]
    assert step_result.status == "failed"
    assert step_result.output is None
    assert step_result.error == "RuntimeError: database offline"


@pytest.mark.anyio
async def test_workflow_engine_honors_distinct_node_agent_with_default_runtime() -> None:
    """WorkflowEngine creates a runtime targeting node.agent while inheriting default_runtime policies."""

    default_model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="from-default-model")]])
    custom_model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="from-custom-agent")]])
    root_agent = Agent(name="root", instructions="root rules", model=default_model)
    other_agent = Agent(name="other", instructions="other rules", model=custom_model)
    inherited_agent = Agent(name="inherited", instructions="inherited rules")

    default_rt = AgentRuntime(
        target=root_agent,
        default_model=default_model,
        budget=TurnBudget(max_turns=3),
    )
    wf = DynamicWorkflow("multi-agent")
    wf.add_node("custom", agent=other_agent)
    wf.add_node("inherited", agent=inherited_agent)

    ctx = await WorkflowEngine(default_runtime=default_rt).execute_run(wf, initial_state={"input": "hello"})
    assert ctx.node_outputs["custom"] == "from-custom-agent"
    assert ctx.node_outputs["inherited"] == "from-default-model"
    assert custom_model.call_history[0]["system_instruction"] == "other rules"
    assert default_model.call_history[0]["system_instruction"] == "inherited rules"


@pytest.mark.parametrize(
    ("node", "match"),
    [
        (WorkflowNode(name="empty"), "requires either an agent or a handler"),
        (WorkflowNode(name="zero", handler=lambda _c: 1, timeout_seconds=0.0), "timeout_seconds"),
        (WorkflowNode(name="neg", handler=lambda _c: 1, timeout_seconds=-1.0), "timeout_seconds"),
        (WorkflowNode(name="nan", handler=lambda _c: 1, timeout_seconds=float("nan")), "timeout_seconds"),
        (WorkflowNode(name="inf", handler=lambda _c: 1, timeout_seconds=float("inf")), "timeout_seconds"),
        (WorkflowNode(name="bool", handler=lambda _c: 1, timeout_seconds=True), "timeout_seconds"),
    ],
)
def test_dynamic_workflow_add_node_validates_prebuilt_node(node: WorkflowNode, match: str) -> None:
    """DynamicWorkflow.add_node validates target presence and timeout_seconds on prebuilt WorkflowNode."""
    wf = DynamicWorkflow("validated")
    with pytest.raises(ValueError, match=match):
        wf.add_node(node)

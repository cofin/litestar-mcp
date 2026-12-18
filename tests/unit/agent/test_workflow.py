"""Unit tests for DynamicWorkflow and WorkflowEngine."""

from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from typing import Annotated, Any, cast

import anyio
import msgspec
import pytest
from litestar.params import Dependency

from litestar_mcp.agent.classifiers._types import (
    Binary,
    BinaryAnswer,
    Choice,
    ChoiceAnswer,
    ClassifierResponse,
    Question,
    RefusalAnswer,
    Score,
    ScoreAnswer,
)
from litestar_mcp.agent.guards import TurnBudget
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import (
    AgentRuntime,
    HookContext,
    RuntimeHook,
    TurnCancelledError,
    TurnRequest,
    TurnResponse,
)
from litestar_mcp.agent.spec import Agent, AgentMessage
from litestar_mcp.agent.workflow import (
    DEFAULT_ROUTE,
    ClassifierNode,
    DynamicWorkflow,
    JoinNode,
    RequestInput,
    RetryConfig,
    RouteDecision,
    StepResult,
    ToolNode,
    WorkflowContext,
    WorkflowEngine,
    WorkflowEvent,
    WorkflowNode,
    run_workflow_node,
    should_skip,
)
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.observability import SpanManager
from litestar_mcp.core.tools import tool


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
            options: Any = None,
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
        (WorkflowNode(name="bad_visits_zero", handler=lambda _c: 1, max_visits=0), "max_visits"),
        (WorkflowNode(name="bad_visits_neg", handler=lambda _c: 1, max_visits=-2), "max_visits"),
        (WorkflowNode(name="bad_visits_bool", handler=lambda _c: 1, max_visits=True), "max_visits"),
        (
            WorkflowNode(name="bad_schema", handler=lambda _c: 1, output_schema=cast("type[Any]", "invalid")),
            "output_schema",
        ),
    ],
)
def test_dynamic_workflow_add_node_validates_prebuilt_node(node: WorkflowNode, match: str) -> None:
    """DynamicWorkflow.add_node validates target presence, timeout_seconds, max_visits, and schema."""
    wf = DynamicWorkflow("validated")
    with pytest.raises(ValueError, match=match):
        wf.add_node(node)


class _WorkflowInput(msgspec.Struct):
    """Schema for workflow input validation tests."""

    query: str
    count: int


class _NodeOutput(msgspec.Struct):
    """Schema for node output validation tests."""

    answer: str
    score: int


class _WorkflowOutput(msgspec.Struct):
    """Schema for final workflow state validation tests."""

    query: str
    count: int
    produce: _NodeOutput


@pytest.mark.anyio
@pytest.mark.parametrize("use_join_node", [False, True])
async def test_diamond_merge_executes_when_one_branch_skipped(use_join_node: bool) -> None:
    """Diamond merge runs when one upstream branch completes and the sibling branch skips."""
    wf = DynamicWorkflow("diamond")
    wf.add_node("a", handler=lambda _c: "seed")
    wf.add_node("b", handler=lambda c: f"{c.node_outputs['a']}:b", depends_on=["a"])
    wf.add_node("c", handler=lambda _c: "never", depends_on=["a"], condition=lambda _c: False)
    if use_join_node:
        wf.add_node(JoinNode(name="d", depends_on=("b", "c")))
    else:
        wf.add_node(
            "d", handler=lambda c: {"b": c.node_outputs.get("b"), "c": c.node_outputs.get("c")}, depends_on=["b", "c"]
        )

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.step_results["b"].status == "completed"
    assert ctx.step_results["c"].status == "skipped"
    assert ctx.node_outputs["c"] is None
    assert ctx.step_results["d"].status == "completed"
    assert ctx.node_outputs["d"] == {"b": "seed:b", "c": None}


@pytest.mark.anyio
async def test_single_and_all_skipped_branches_still_skip_downstream() -> None:
    """Downstream node skips when its sole upstream or all upstream branches skip."""
    wf_single = DynamicWorkflow("single-skip")
    wf_single.add_node("opt", handler=lambda _c: "x", condition=lambda _c: False)
    wf_single.add_node("final", handler=lambda _c: "y", depends_on=["opt"])

    ctx_single = await WorkflowEngine().execute_run(wf_single)
    assert ctx_single.step_results["opt"].status == "skipped"
    assert ctx_single.step_results["final"].status == "skipped"

    wf_all = DynamicWorkflow("all-skip")
    wf_all.add_node("root", handler=lambda _c: "go")
    wf_all.add_node("b", handler=lambda _c: "b", depends_on=["root"], condition=lambda _c: False)
    wf_all.add_node("c", handler=lambda _c: "c", depends_on=["root"], condition=lambda _c: False)
    wf_all.add_node(JoinNode(name="d", depends_on=("b", "c")))

    ctx_all = await WorkflowEngine().execute_run(wf_all)
    assert ctx_all.step_results["d"].status == "skipped"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("decision", "expected_statuses", "expected_join"),
    [
        (
            RouteDecision("fast", output="go-fast"),
            {"a": "completed", "b": "skipped", "c": "skipped", "join": "completed"},
            {"a": "a:go-fast", "b": None, "c": None},
        ),
        (
            "slow",
            {"a": "skipped", "b": "completed", "c": "skipped", "join": "completed"},
            {"a": None, "b": "b:slow", "c": None},
        ),
        (
            RouteDecision(("fast", "slow"), output="both"),
            {"a": "completed", "b": "completed", "c": "skipped", "join": "completed"},
            {"a": "a:both", "b": "b:both", "c": None},
        ),
        (
            RouteDecision("unknown", output="fallback"),
            {"a": "skipped", "b": "skipped", "c": "completed", "join": "completed"},
            {"a": None, "b": None, "c": "c:fallback"},
        ),
    ],
)
async def test_routed_edges_and_default_route(
    decision: RouteDecision | str,
    expected_statuses: dict[str, str],
    expected_join: dict[str, Any],
) -> None:
    """Routed edges activate selected targets, fallback to DEFAULT_ROUTE, and skip untaken branches."""
    wf = DynamicWorkflow("routed")
    wf.add_node("router", handler=lambda _c: decision)
    wf.add_node("a", handler=lambda c: f"a:{c.node_outputs['router']}")
    wf.add_node("b", handler=lambda c: f"b:{c.node_outputs['router']}")
    wf.add_node("c", handler=lambda c: f"c:{c.node_outputs['router']}")
    wf.add_node(JoinNode(name="join", depends_on=("a", "b", "c")))
    wf.add_routes("router", {"fast": "a", "slow": "b", DEFAULT_ROUTE: "c"})

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.step_results["a"].status == expected_statuses["a"]
    assert ctx.step_results["b"].status == expected_statuses["b"]
    assert ctx.step_results["c"].status == expected_statuses["c"]
    assert ctx.step_results["join"].status == expected_statuses["join"]
    assert ctx.node_outputs["join"] == expected_join


@pytest.mark.anyio
async def test_cycle_guards_reject_unconditional_and_bound_routed() -> None:
    """Unconditional cycles and missing entry nodes fail validation; routed cycles obey max_visits."""
    engine = WorkflowEngine()

    self_loop = DynamicWorkflow("self-loop")
    self_loop.add_node("n1", handler=lambda _c: 1, depends_on=["n1"])
    with pytest.raises(RuntimeError, match="circular or unresolved"):
        engine.validate_dependencies(self_loop)

    no_entry = DynamicWorkflow("no-entry")
    no_entry.add_node("gen", handler=lambda _c: 1)
    no_entry.add_node("rev", handler=lambda _c: "retry", depends_on=["gen"])
    no_entry.add_routes("rev", {"retry": "gen"})
    with pytest.raises(RuntimeError, match="circular or unresolved"):
        engine.validate_dependencies(no_entry)

    bad_edge = DynamicWorkflow("bad-edge")
    bad_edge.add_node("a", handler=lambda _c: 1)
    bad_edge.add_edge("a", "missing")
    with pytest.raises(ValueError, match="does not exist"):
        engine.validate_dependencies(bad_edge)

    bounded = DynamicWorkflow("bounded-loop", max_visits=5)

    def _generate(ctx: WorkflowContext) -> int:
        attempt = int(ctx.state.get("attempt", 0)) + 1
        ctx.state["attempt"] = attempt
        return attempt

    def _review(ctx: WorkflowContext) -> RouteDecision:
        attempt = int(ctx.node_outputs["generate"])
        if attempt < 3:
            return RouteDecision("retry", output=f"revise-{attempt}")
        return RouteDecision("approve", output=f"approved-{attempt}")

    bounded.add_node("generate", handler=_generate, loop_entry=True)
    bounded.add_node("review", handler=_review, depends_on=["generate"])
    bounded.add_node("publish", handler=lambda c: f"published:{c.node_outputs['review']}")
    bounded.add_routes("review", {"retry": "generate", "approve": "publish"})

    ctx = await engine.execute_run(bounded)
    assert ctx.status == "completed"
    assert ctx.visit_counts["generate"] == 3
    assert ctx.visit_counts["review"] == 3
    assert ctx.node_outputs["publish"] == "published:approved-3"

    exceeded = DynamicWorkflow("exceeded-loop", max_visits=2)
    exceeded.add_node("generate", handler=_generate, loop_entry=True)
    exceeded.add_node("review", handler=lambda _c: RouteDecision("retry", output="again"), depends_on=["generate"])
    exceeded.add_node("publish", handler=lambda _c: "done")
    exceeded.add_routes("review", {"retry": "generate", "approve": "publish"})

    with pytest.raises(RuntimeError, match="max_visits"):
        await engine.execute_run(exceeded)


@pytest.mark.anyio
async def test_join_node_all_any_and_allow_failed_modes() -> None:
    """JoinNode supports all/any completion modes, pass-through aggregation, and allow_failed."""
    events: list[str] = []

    async def _fast(ctx: WorkflowContext) -> str:
        events.append("fast-done")
        return "fast-val"

    async def _slow(ctx: WorkflowContext) -> str:
        await anyio.sleep(0.03)
        events.append("slow-done")
        return "slow-val"

    def _join_handler(c: WorkflowContext) -> dict[str, Any]:
        events.append("join-ran")
        return dict(c.node_outputs)

    wf_any = DynamicWorkflow("join-any")
    wf_any.add_node("start", handler=lambda _c: "go")
    wf_any.add_node("fast", handler=_fast, depends_on=["start"])
    wf_any.add_node("slow", handler=_slow, depends_on=["start"])
    wf_any.add_node(
        JoinNode(
            name="join",
            depends_on=("fast", "slow"),
            join_mode="any",
            handler=_join_handler,
        )
    )

    ctx_any = await WorkflowEngine().execute_run(wf_any)
    assert ctx_any.status == "completed"
    assert events.count("join-ran") == 1
    assert events.index("join-ran") < events.index("slow-done")

    defer_ctx = WorkflowContext(
        step_results={"c": StepResult(node_name="c", output=None, status="skipped")},
    )
    any_join = JoinNode(name="j", depends_on=("b", "c"), join_mode="any")
    assert should_skip(any_join, defer_ctx) is False
    defer_ctx.step_results["b"] = StepResult(node_name="b", output=None, status="skipped")
    assert should_skip(any_join, defer_ctx) is True

    fail_ctx = WorkflowContext(
        node_outputs={"ok": "good"},
        step_results={
            "ok": StepResult(node_name="ok", output="good", status="completed"),
            "bad": StepResult(node_name="bad", output=None, status="failed", error="boom"),
        },
    )
    strict_join = JoinNode(name="strict", depends_on=("ok", "bad"), allow_failed=False)
    tolerant_join = JoinNode(name="tolerant", depends_on=("ok", "bad"), allow_failed=True)
    assert should_skip(strict_join, fail_ctx) is True
    assert should_skip(tolerant_join, fail_ctx) is False
    aggregated = await run_workflow_node(tolerant_join, fail_ctx)
    assert aggregated == {"ok": "good"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("initial_state", "node_payload", "expect_error", "match"),
    [
        ({"query": "hello", "count": 2}, {"answer": "world", "score": 10}, False, ""),
        ({"query": "hello", "count": "bad"}, {"answer": "world", "score": 10}, True, "input_schema"),
        ({"query": "hello", "count": 2}, {"answer": "world", "score": "bad"}, True, "output_schema"),
    ],
)
async def test_typed_input_and_output_schemas(
    initial_state: dict[str, Any],
    node_payload: dict[str, Any],
    expect_error: bool,
    match: str,
) -> None:
    """DynamicWorkflow and WorkflowNode enforce msgspec schemas and unwrap RouteDecision outputs."""
    wf = DynamicWorkflow("typed", input_schema=_WorkflowInput, output_schema=_WorkflowOutput)
    wf.add_node(
        "produce",
        handler=lambda _c: RouteDecision("next", output=node_payload),
        output_schema=_NodeOutput,
    )
    wf.add_node("skip_me", handler=lambda _c: "never", condition=lambda _c: False)
    wf.add_node("done", handler=lambda c: c.node_outputs["produce"])
    wf.add_routes("produce", {"next": "done"})

    engine = WorkflowEngine()
    if expect_error:
        with pytest.raises(ValueError, match=match):
            await engine.execute_run(wf, initial_state=initial_state)
        return

    ctx = await engine.execute_run(wf, initial_state=initial_state)
    assert ctx.status == "completed"
    assert ctx.step_results["produce"].output == node_payload
    assert ctx.node_outputs["produce"] == node_payload
    assert ctx.state["produce"] == node_payload
    assert ctx.step_results["skip_me"].status == "skipped"
    assert ctx.node_outputs["skip_me"] is None
    assert ctx.state["skip_me"] is None


@pytest.mark.anyio
async def test_workflow_output_schema_skipped_when_run_fails() -> None:
    """Workflow output_schema validation enforces on completion and skips when a node fails."""
    wf_bad_out = DynamicWorkflow("bad-wf-out", output_schema=_WorkflowOutput)
    wf_bad_out.add_node("produce", handler=lambda _c: {"answer": "ok", "score": 1})
    with pytest.raises(ValueError, match="output_schema"):
        await WorkflowEngine().execute_run(wf_bad_out, initial_state={"query": "q", "count": "bad"})

    wf = DynamicWorkflow("fail-typed", output_schema=_WorkflowOutput)
    wf.add_node("produce", handler=lambda _c: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        await WorkflowEngine().execute_run(wf, initial_state={"query": "q", "count": 1})


class _StubClassifier:
    """In-memory Classifier test double returning predetermined answers."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self._answers = answers
        self.calls: list[tuple[str, dict[str, Question]]] = []

    async def classify(self, content: str, questions: Mapping[str, Question]) -> ClassifierResponse:
        """Record classification request and return configured ClassifierResponse."""
        self.calls.append((content, dict(questions)))
        return ClassifierResponse(answers=dict(self._answers), model="stub-classifier")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["args_fn", "input_key", "state_properties"])
async def test_tool_node_executes_with_mapped_args_and_context(mode: str) -> None:
    """ToolNode executes @tool and plain callables with ToolContext DI and arg mapping."""

    @tool
    async def greet_user(
        name: str,
        times: int,
        ctx: ToolContext,
        prefix: Annotated[str, Dependency()],
    ) -> str:
        return f"{prefix}:{ctx.user}:{name}" * times

    def plain_multiply(value: int, factor: int = 2) -> int:
        return value * factor

    wf = DynamicWorkflow("tool-wf")
    if mode == "args_fn":
        wf.add_node(
            ToolNode(
                name="greet",
                tool=greet_user,
                args_fn=lambda c: {"name": str(c["target"]), "times": 2},
            )
        )
        initial_state: dict[str, Any] = {"target": "ada"}
    elif mode == "input_key":
        wf.add_node(
            ToolNode(
                name="greet",
                tool=greet_user,
                input_key="payload",
            )
        )
        initial_state = {"payload": {"name": "grace", "times": 1}}
    else:
        wf.add_node("upstream", handler=lambda _c: 2)
        wf.add_node(
            ToolNode(
                name="greet",
                tool=greet_user,
                depends_on=("upstream",),
            )
        )
        initial_state = {"name": "linus", "times": 2}

    wf.add_node(
        ToolNode(
            name="plain",
            tool=plain_multiply,
            args_fn=lambda _c: {"value": 6, "factor": 3},
        )
    )

    tool_ctx = ToolContext(
        user="alice",
        dependency_resolver=lambda name, _hint, _tc: "hi" if name == "prefix" else "",
    )
    ctx = await WorkflowEngine().execute_run(wf, initial_state=initial_state, tool_context=tool_ctx)

    assert ctx.status == "completed"
    assert ctx.node_outputs["plain"] == 18
    if mode == "args_fn":
        assert ctx.node_outputs["greet"] == "hi:alice:adahi:alice:ada"
    elif mode == "input_key":
        assert ctx.node_outputs["greet"] == "hi:alice:grace"
    else:
        assert ctx.node_outputs["greet"] == "hi:alice:linushi:alice:linus"

    with pytest.raises(ValueError, match="requires a tool"):
        DynamicWorkflow("bad-tool").add_node(ToolNode(name="missing"))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("questions", "answers", "threshold", "route_question", "routes", "expected_target", "expected_out"),
    [
        (
            {"intent": Choice(labels=("billing", "support"))},
            {"intent": ChoiceAnswer(choice="billing")},
            None,
            None,
            {"billing": "a", "support": "b", DEFAULT_ROUTE: "fallback"},
            "a",
            "a",
        ),
        (
            {"approved": Binary()},
            {"approved": BinaryAnswer(probability=0.35, passed=True)},
            None,
            None,
            {"true": "a", "false": "b"},
            "a",
            "a",
        ),
        (
            {"approved": Binary()},
            {"approved": BinaryAnswer(probability=0.65, passed=False)},
            0.6,
            None,
            {"true": "a", "false": "b"},
            "a",
            "a",
        ),
        (
            {"quality": Score(levels=("low", "med", "high"))},
            {"quality": ScoreAnswer(score=2.0)},
            None,
            None,
            {"2.0": "a", DEFAULT_ROUTE: "fallback"},
            "a",
            "a",
        ),
        (
            {"quality": Score(levels=("low", "med", "high"))},
            {"quality": ScoreAnswer(score=1.4)},
            1.5,
            None,
            {"true": "a", "false": "b"},
            "b",
            "b",
        ),
        (
            {"intent": Choice(labels=("billing", "support")), "urgent": Binary()},
            {"intent": ChoiceAnswer(choice="support"), "urgent": BinaryAnswer(probability=0.9, passed=True)},
            None,
            "intent",
            {"billing": "a", "support": "b"},
            "b",
            "b",
        ),
        (
            {"intent": Choice(labels=("billing", "support"))},
            {"intent": RefusalAnswer(reason="unsafe content")},
            None,
            None,
            {"billing": "a", DEFAULT_ROUTE: "fallback"},
            "fallback",
            "fallback",
        ),
    ],
)
async def test_classifier_node_routes_and_stores_answer_key(
    questions: dict[str, Question],
    answers: dict[str, Any],
    threshold: float | None,
    route_question: str | None,
    routes: dict[str, str],
    expected_target: str,
    expected_out: str,
) -> None:
    """ClassifierNode drives routed edges, persists answer_key, and handles refusals."""
    classifier = _StubClassifier(answers)
    wf = DynamicWorkflow("clf-wf")
    wf.add_node(
        ClassifierNode(
            name="clf",
            classifier=classifier,
            questions=questions,
            route_question=route_question,
            threshold=threshold,
            answer_key="clf_result",
            routes=routes,
        )
    )
    wf.add_node("a", handler=lambda _c: "a")
    wf.add_node("b", handler=lambda _c: "b")
    wf.add_node("fallback", handler=lambda _c: "fallback")

    ctx = await WorkflowEngine().execute_run(wf, initial_state={"input": "check this"})
    assert ctx.status == "completed"
    assert isinstance(ctx.state["clf_result"], ClassifierResponse)
    assert ctx.node_outputs["clf"] == ctx.state["clf_result"]
    assert ctx.step_results[expected_target].status == "completed"
    assert ctx.node_outputs[expected_target] == expected_out
    assert classifier.calls[0][0] == "check this"


@pytest.mark.anyio
async def test_classifier_node_validation_and_unmapped_refusal() -> None:
    """ClassifierNode validates route targets, non-empty questions, and unmapped refusals."""
    refusal_clf = _StubClassifier({"intent": RefusalAnswer(reason="blocked")})

    bad_routes_wf = DynamicWorkflow("bad-routes")
    bad_routes_wf.add_node(
        ClassifierNode(
            name="clf",
            classifier=refusal_clf,
            questions={"intent": Choice(labels=("a", "b"))},
            routes={"a": "nonexistent"},
        )
    )
    with pytest.raises(ValueError, match="does not exist"):
        WorkflowEngine.validate_dependencies(bad_routes_wf)

    unmapped_refusal_wf = DynamicWorkflow("unmapped-refusal")
    unmapped_refusal_wf.add_node(
        ClassifierNode(
            name="clf",
            classifier=refusal_clf,
            questions={"intent": Choice(labels=("a", "b"))},
            routes={"a": "node_a"},
        )
    )
    unmapped_refusal_wf.add_node("node_a", handler=lambda _c: "a")
    with pytest.raises(RuntimeError, match="blocked"):
        await WorkflowEngine().execute_run(unmapped_refusal_wf, initial_state={"input": "bad"})

    empty_q_wf = DynamicWorkflow("empty-q")
    empty_q_wf.add_node(ClassifierNode(name="clf", classifier=refusal_clf, questions={}))
    with pytest.raises(ValueError, match="at least one question"):
        await WorkflowEngine().execute_run(empty_q_wf)

    ambiguous_wf = DynamicWorkflow("ambiguous")
    ambiguous_wf.add_node(
        ClassifierNode(
            name="clf",
            classifier=_StubClassifier(
                {"q1": BinaryAnswer(probability=0.9, passed=True), "q2": BinaryAnswer(probability=0.1, passed=False)}
            ),
            questions={"q1": Binary(), "q2": Binary()},
        )
    )
    with pytest.raises(ValueError, match="multiple questions"):
        await WorkflowEngine().execute_run(ambiguous_wf)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("items", "max_workers", "expected_order"),
    [
        ([3, 1, 2], 2, [30, 10, 20]),
        ([], 2, []),
    ],
)
async def test_parallel_worker_bounds_concurrency_and_preserves_order(
    items: list[int],
    max_workers: int,
    expected_order: list[int],
) -> None:
    """parallel_worker bounds active concurrency to max_parallel_workers and preserves order."""
    active = 0
    max_active = 0

    async def _worker(ctx: WorkflowContext) -> int:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            item = int(ctx.state["item"])
            await anyio.sleep(0.01 * item)
            return item * 10
        finally:
            active -= 1

    wf = DynamicWorkflow("fanout")
    wf.add_node("seed", handler=lambda _c: items)
    wf.add_node(
        "map_items",
        handler=_worker,
        depends_on=["seed"],
        parallel_worker=True,
        max_parallel_workers=max_workers,
    )

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.node_outputs["map_items"] == expected_order
    assert max_active <= max_workers


@pytest.mark.anyio
@pytest.mark.parametrize("bad_limit", [0, -1, True, False])
async def test_parallel_worker_validation_and_string_rejection(bad_limit: int | bool) -> None:
    """parallel_worker rejects invalid max_parallel_workers bounds and string item inputs."""
    with pytest.raises(ValueError, match="max_parallel_workers"):
        WorkflowNode(name="bad", handler=lambda _c: 1, parallel_worker=True, max_parallel_workers=bad_limit)

    wf = DynamicWorkflow("str-items")
    wf.add_node("seed", handler=lambda _c: "abc")
    wf.add_node("map_items", handler=lambda c: c.state["item"], depends_on=["seed"], parallel_worker=True)
    with pytest.raises(TypeError, match="non-string Sequence"):
        await WorkflowEngine().execute_run(wf)


@pytest.mark.anyio
async def test_nested_workflow_node_propagates_state_and_validates_recursively() -> None:
    """Nested workflow nodes propagate initial state, ToolContext, and recursive validation."""

    @tool
    def child_tool(value: int, ctx: ToolContext) -> str:
        return f"{ctx.user}:{value * 2}"

    sub_wf = DynamicWorkflow("child")
    sub_wf.add_node(
        ToolNode(
            name="child_step",
            tool=child_tool,
            args_fn=lambda c: {"value": int(c.state["seed"])},
        )
    )

    parent_wf = DynamicWorkflow("parent")
    parent_wf.add_node("prep", handler=lambda _c: 21)
    parent_wf.add_node(
        "nested",
        workflow=sub_wf,
        depends_on=["prep"],
        input_fn=lambda c: {"seed": c.node_outputs["prep"]},
    )

    ctx = await WorkflowEngine().execute_run(parent_wf, tool_context=ToolContext(user="bob"))
    assert ctx.status == "completed"
    assert ctx.node_outputs["nested"] == {"seed": 21, "child_step": "bob:42"}

    self_ref = DynamicWorkflow("self-ref")
    with pytest.raises(ValueError, match="recursively"):
        self_ref.add_node("loop", workflow=self_ref)

    broken_sub = DynamicWorkflow("broken-sub")
    broken_sub.add_node("step", handler=lambda _c: 1, depends_on=["missing_dep"])
    outer_invalid = DynamicWorkflow("outer-invalid")
    outer_invalid.add_node("sub", workflow=broken_sub)
    with pytest.raises(ValueError, match="unknown node 'missing_dep'"):
        WorkflowEngine.validate_dependencies(outer_invalid)


@pytest.mark.anyio
async def test_ctx_run_node_dynamic_execution_and_outside_engine_error() -> None:
    """ctx.run_node executes nodes dynamically inside an active run and fails outside WorkflowEngine."""
    outside_ctx = WorkflowContext()
    with pytest.raises(RuntimeError, match="active WorkflowEngine run"):
        await outside_ctx.run_node("helper")

    wf = DynamicWorkflow("dynamic-run-node")
    wf.add_node("helper", handler=lambda c: f"help:{c.state.get('tag', 'none')}")
    wf.add_node("done", handler=lambda _c: "done")

    async def _caller(c: WorkflowContext) -> RouteDecision:
        out = await c.run_node("helper", state_overrides={"tag": "urgent"}, use_as_output=True)
        adhoc_out = await c.run_node(
            WorkflowNode(name="adhoc_node", handler=lambda x: f"adhoc:{x.state['tag']}"),
            state_overrides={"tag": "fast"},
            use_as_output=False,
        )
        return RouteDecision("done", output=f"caller->{out}:{adhoc_out}")

    wf.add_node("main", handler=_caller)
    wf.add_routes("main", {"done": "done", "unused": "helper"})

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.node_outputs["main"] == "caller->help:urgent:adhoc:fast"
    assert ctx.node_outputs["helper"] == "help:urgent"
    assert "helper" not in ctx.state
    assert ctx.state["adhoc_node"] == "adhoc:fast"
    assert "tag" not in ctx.state

    with pytest.raises(RuntimeError, match="active WorkflowEngine run"):
        await ctx.run_node("helper")

    missing_wf = DynamicWorkflow("missing-run-node")
    missing_wf.add_node("main", handler=lambda c: c.run_node("does_not_exist"))
    with pytest.raises(KeyError, match="does_not_exist"):
        await WorkflowEngine().execute_run(missing_wf)


@pytest.mark.anyio
async def test_retry_config_isolates_healthy_siblings() -> None:
    """RetryConfig retries failing nodes in place without cancelling healthy sibling branches."""
    flaky_calls = 0
    healthy_calls = 0

    async def _flaky(_ctx: WorkflowContext) -> str:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls < 3:
            msg = f"transient-{flaky_calls}"
            raise RuntimeError(msg)
        return "flaky-ok"

    async def _healthy(_ctx: WorkflowContext) -> str:
        nonlocal healthy_calls
        healthy_calls += 1
        await anyio.sleep(0.02)
        return "healthy-ok"

    wf = DynamicWorkflow("sibling-isolation")
    wf.add_node(
        "flaky",
        handler=_flaky,
        retry=RetryConfig(max_attempts=3, initial_delay=0.0, backoff_factor=2.0),
    )
    wf.add_node("healthy", handler=_healthy)
    wf.add_node(JoinNode(name="merge", depends_on=["flaky", "healthy"], join_mode="all"))

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert flaky_calls == 3
    assert healthy_calls == 1
    assert ctx.node_outputs["flaky"] == "flaky-ok"
    assert ctx.node_outputs["healthy"] == "healthy-ok"
    assert ctx.node_outputs["merge"] == {"flaky": "flaky-ok", "healthy": "healthy-ok"}

    policy = RetryConfig(
        max_attempts=4,
        initial_delay=0.5,
        backoff_factor=2.0,
        max_delay=1.5,
        retry_on=(RuntimeError,),
        retry_predicate=lambda exc: "skip" not in str(exc),
    )
    assert policy.get_retry_delay(1) == 0.5
    assert policy.get_retry_delay(2) == 1.0
    assert policy.get_retry_delay(3) == 1.5
    assert policy.should_retry(RuntimeError("ok"), 1) is True
    assert policy.should_retry(RuntimeError("skip this"), 1) is False
    assert policy.should_retry(ValueError("wrong type"), 1) is False
    assert policy.should_retry(RuntimeError("ok"), 4) is False
    assert policy.should_retry(RequestInput("ask"), 1) is False
    assert policy.should_retry(TurnCancelledError("cancel"), 1) is False
    assert policy.should_retry(cast("Exception", anyio.get_cancelled_exc_class()()), 1) is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": True},
        {"initial_delay": -0.1},
        {"initial_delay": float("nan")},
        {"backoff_factor": 0.5},
        {"backoff_factor": float("inf")},
        {"max_delay": -1.0},
    ],
)
async def test_retry_config_exhausted_and_validation(bad_kwargs: dict[str, Any]) -> None:
    """RetryConfig validates bounds and fails the run when retries are exhausted or non-retryable."""
    with pytest.raises(ValueError):
        RetryConfig(**bad_kwargs)

    attempts = 0

    def _always_fails(_ctx: WorkflowContext) -> str:
        nonlocal attempts
        attempts += 1
        msg = "permanent"
        raise RuntimeError(msg)

    wf = DynamicWorkflow("exhausted-retries")
    wf.add_node("flaky", handler=_always_fails, retry=RetryConfig(max_attempts=2, initial_delay=0.0))

    captured_ctx: list[WorkflowContext] = []

    def _capture_and_fail(ctx: WorkflowContext) -> str:
        captured_ctx.append(ctx)
        return _always_fails(ctx)

    wf_capture = DynamicWorkflow("exhausted-capture")
    wf_capture.add_node("flaky", handler=_capture_and_fail, retry=RetryConfig(max_attempts=2, initial_delay=0.0))

    with pytest.raises(RuntimeError, match="permanent"):
        await WorkflowEngine().execute_run(wf_capture)

    assert attempts == 2
    assert captured_ctx[0].status == "failed"
    assert captured_ctx[0].step_results["flaky"].status == "failed"
    assert captured_ctx[0].step_results["flaky"].error == "RuntimeError: permanent"


class _ApprovalPayload(msgspec.Struct):
    approved: bool
    note: str


@pytest.mark.anyio
@pytest.mark.parametrize("rerun_on_resume", [True, False])
async def test_request_input_pause_and_resume_rerun_semantics(rerun_on_resume: bool) -> None:
    """RequestInput pauses runs and resume_run honors rerun_on_resume, lookup order, and schemas."""
    review_runs = 0

    def _review_handler(ctx: WorkflowContext) -> Any:
        nonlocal review_runs
        review_runs += 1
        if "review" not in ctx.resume_inputs:
            prompt_msg = "Provide approval"
            raise RequestInput(
                prompt_msg,
                interrupt_id="int-review",
                payload={"item": ctx.node_outputs["prep"]},
                response_schema=_ApprovalPayload,
                rerun_on_resume=rerun_on_resume,
            )
        decision = cast("_ApprovalPayload", ctx.resume_inputs["int-review"])
        return f"rerun:{decision.approved}:{decision.note}"

    wf = DynamicWorkflow("hitl-flow")
    wf.add_node("prep", handler=lambda _c: "draft-1")
    wf.add_node("review", handler=_review_handler, depends_on=["prep"])
    wf.add_node("finish", handler=lambda c: f"done:{c.node_outputs['review']}", depends_on=["review"])

    engine = WorkflowEngine()
    paused_ctx = await engine.execute_run(wf)

    assert paused_ctx.status == "paused"
    assert paused_ctx.step_results["prep"].status == "completed"
    assert paused_ctx.step_results["review"].status == "paused"
    assert "finish" not in paused_ctx.step_results
    assert len(paused_ctx.pending_interrupts) == 1
    assert paused_ctx.pending_interrupts[0].interrupt_id == "int-review"
    assert paused_ctx.pending_interrupts[0].node_name == "review"
    assert paused_ctx.pending_interrupts[0].payload == {"item": "draft-1"}

    with pytest.raises(ValueError, match="response_schema"):
        await engine.resume_run(wf, paused_ctx, inputs={"int-review": {"approved": "not-bool"}})

    still_paused = await engine.resume_run(wf, paused_ctx, inputs={})
    assert still_paused.status == "paused"
    assert len(still_paused.pending_interrupts) == 1

    resumed_ctx = await engine.resume_run(
        wf,
        paused_ctx,
        inputs={"int-review": {"approved": True, "note": "ship"}, "review": {"approved": False, "note": "ignored"}},
    )
    assert resumed_ctx.status == "completed"
    assert resumed_ctx.pending_interrupts == []
    if rerun_on_resume:
        assert review_runs == 2
        assert resumed_ctx.node_outputs["review"] == "rerun:True:ship"
        assert resumed_ctx.node_outputs["finish"] == "done:rerun:True:ship"
    else:
        assert review_runs == 1
        assert isinstance(resumed_ctx.node_outputs["review"], _ApprovalPayload)
        assert resumed_ctx.node_outputs["review"].note == "ship"
        assert "done:_ApprovalPayload" in str(resumed_ctx.node_outputs["finish"])

    with pytest.raises(ValueError, match="expected 'paused'"):
        await engine.resume_run(wf, resumed_ctx, inputs={})


@pytest.mark.anyio
async def test_request_input_multi_interrupt_ambiguity_and_nested_propagation() -> None:
    """resume_run rejects ambiguous node_name keys, preserves unanswered interrupts, and propagates nested pauses."""
    ambiguous_wf = DynamicWorkflow("ambiguous-hitl")
    ambiguous_wf.add_node("only", handler=lambda _c: "ok")
    ambiguous_ctx = WorkflowContext(
        status="paused",
        pending_interrupts=[
            RequestInput("first", interrupt_id="i1", node_name="dup"),
            RequestInput("second", interrupt_id="i2", node_name="dup"),
        ],
    )
    engine = WorkflowEngine()
    with pytest.raises(ValueError, match="Ambiguous resume input"):
        await engine.resume_run(ambiguous_wf, ambiguous_ctx, inputs={"dup": "val"})

    partial_ctx = await engine.resume_run(ambiguous_wf, ambiguous_ctx, inputs={"i1": "first-ans"})
    assert partial_ctx.status == "paused"
    assert [intr.interrupt_id for intr in partial_ctx.pending_interrupts] == ["i2"]

    child_wf = DynamicWorkflow("child-hitl")
    child_wf.add_node("ask", handler=lambda _c: (_ for _ in ()).throw(RequestInput("child-ask", rerun_on_resume=False)))

    parent_wf = DynamicWorkflow("parent-hitl")
    parent_wf.add_node("nested", workflow=child_wf)
    parent_wf.add_node("after", handler=lambda c: f"after:{c.node_outputs['nested']}", depends_on=["nested"])

    paused_parent = await engine.execute_run(parent_wf)
    assert paused_parent.status == "paused"
    assert paused_parent.pending_interrupts[0].node_name == "nested"
    resumed_parent = await engine.resume_run(parent_wf, paused_parent, inputs={"nested": {"approved": True}})
    assert resumed_parent.status == "completed"
    assert resumed_parent.node_outputs["after"] == "after:{'approved': True}"


class _SlowCancelModel(MockModelClient):
    def __init__(self) -> None:
        super().__init__(responses=[])

    async def stream_turn(
        self,
        *,
        system_instruction: str | None = None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Any] = (),
        options: Any = None,
    ) -> AsyncIterator[ModelDelta]:
        await anyio.sleep(5.0)
        yield ModelDelta(event_type="delta", text="unreachable")


@pytest.mark.anyio
async def test_stream_run_emits_lifecycle_events_and_respects_cancel_event() -> None:
    """stream_run emits ordered WorkflowEvents and stops cleanly on cooperative cancel_event."""
    retry_attempts = 0

    def _flaky_step(_ctx: WorkflowContext) -> str:
        nonlocal retry_attempts
        retry_attempts += 1
        if retry_attempts == 1:
            msg = "try-again"
            raise RuntimeError(msg)
        return "ok"

    wf = DynamicWorkflow("stream-lifecycle")
    wf.add_node("flaky", handler=_flaky_step, retry=RetryConfig(max_attempts=2, initial_delay=0.0))
    wf.add_node("skipped", handler=lambda _c: "never", depends_on=["flaky"], condition=lambda _c: False)
    wf.add_node("after", handler=lambda c: f"{c.node_outputs['flaky']}-done", depends_on=["flaky"])

    engine = WorkflowEngine()
    events: list[WorkflowEvent] = [ev async for ev in engine.stream_run(wf)]
    assert events[0].event_type == "workflow_started"
    assert events[-1].event_type == "workflow_completed"
    assert {"node_started", "node_retrying", "node_completed", "node_skipped"} <= {ev.event_type for ev in events}

    retrying_ev = next(ev for ev in events if ev.event_type == "node_retrying")
    assert (retrying_ev.node_name, retrying_ev.attempt, retrying_ev.error) == (
        "flaky",
        1,
        "RuntimeError: try-again",
    )
    assert events[-1].context is not None
    assert events[-1].context.node_outputs["after"] == "ok-done"

    preset_cancel = anyio.Event()
    preset_cancel.set()
    preset_events = [ev async for ev in engine.stream_run(wf, cancel_event=preset_cancel)]
    assert [ev.event_type for ev in preset_events] == ["workflow_started", "workflow_cancelled"]
    assert preset_events[-1].context is not None
    assert preset_events[-1].context.status == "cancelled"

    cancel_mid_run = anyio.Event()
    cancel_wf = DynamicWorkflow("stream-cancel-agent")
    cancel_wf.add_node("agent_step", agent=Agent(name="slow", model=_SlowCancelModel()))
    cancel_wf.add_node("never_runs", handler=lambda _c: "nope", depends_on=["agent_step"])

    collected_cancel: list[WorkflowEvent] = []
    async for ev in engine.stream_run(cancel_wf, cancel_event=cancel_mid_run):
        collected_cancel.append(ev)
        if ev.event_type == "node_started":
            cancel_mid_run.set()

    assert collected_cancel[-1].event_type == "workflow_cancelled"
    assert collected_cancel[-1].context is not None
    assert collected_cancel[-1].context.status == "cancelled"
    assert collected_cancel[-1].context.step_results["agent_step"].status == "cancelled"
    assert "never_runs" not in collected_cancel[-1].context.step_results


@pytest.mark.anyio
async def test_stream_run_propagates_errors_and_cleans_up_early_exit() -> None:
    """stream_run drains buffered events before re-raising and cancels producer tasks on early consumer exit."""
    engine = WorkflowEngine()

    failing_wf = DynamicWorkflow("stream-fail")
    failing_wf.add_node("boom", handler=lambda _c: (_ for _ in ()).throw(RuntimeError("stream-boom")))
    seen_before_err: list[str] = []
    with pytest.raises(RuntimeError, match="stream-boom"):
        async for ev in engine.stream_run(failing_wf):
            assert ev.run_id
            seen_before_err.append(ev.event_type)
    assert seen_before_err == ["workflow_started", "node_started", "node_failed"]

    early_wf = DynamicWorkflow("stream-early-exit")
    early_wf.add_node("first", handler=lambda _c: "1")
    early_wf.add_node("second", handler=lambda _c: "2", depends_on=["first"])
    early_stream = cast("AsyncGenerator[WorkflowEvent, None]", engine.stream_run(early_wf))
    try:
        first_ev = await anext(early_stream)
        assert first_ev.event_type == "workflow_started"
    finally:
        await early_stream.aclose()


@pytest.mark.anyio
async def test_span_manager_records_workflow_and_node_spans() -> None:
    """SpanManager records workflow.run and workflow.node spans on success and failure."""

    class _RecordingSpan:
        def __init__(self, name: str, attributes: dict[str, Any]) -> None:
            self.name = name
            self.attributes = dict(attributes)
            self.ended = False
            self.exceptions: list[Exception] = []
            self.status: Any = None

        def set_attribute(self, key: str, value: Any) -> None:
            self.attributes[key] = value

        def record_exception(self, exc: Exception) -> None:
            self.exceptions.append(exc)

        def set_status(self, status: Any) -> None:
            self.status = status

        def end(self) -> None:
            self.ended = True

    class _RecordingTracer:
        def __init__(self) -> None:
            self.spans: list[_RecordingSpan] = []

        def start_span(self, name: str, attributes: dict[str, Any], kind: Any = None) -> _RecordingSpan:
            span = _RecordingSpan(name, attributes)
            self.spans.append(span)
            return span

    tracer = _RecordingTracer()
    span_mgr = SpanManager()
    span_mgr.configure_tracer(tracer)

    wf = DynamicWorkflow("traced-wf")
    wf.add_node("step_a", handler=lambda _c: "alpha")
    wf.add_node("step_b", handler=lambda c: f"{c.node_outputs['step_a']}-beta", depends_on=["step_a"])

    default_rt = AgentRuntime(
        target=Agent(name="rt", model=MockModelClient()),
        span_manager=span_mgr,
    )
    engine = WorkflowEngine(default_runtime=default_rt)
    ctx = await engine.execute_run(wf)
    assert ctx.status == "completed"

    assert [s.name for s in tracer.spans] == ["workflow.run", "workflow.node", "workflow.node"]
    assert all(s.ended for s in tracer.spans)
    run_span = tracer.spans[0]
    assert run_span.attributes["workflow.name"] == "traced-wf"
    assert run_span.attributes["workflow.run_id"] == ctx.run_id
    assert run_span.attributes["workflow.status"] == "completed"
    assert tracer.spans[1].attributes["workflow.node"] == "step_a"
    assert tracer.spans[1].attributes["workflow.attempt"] == 1
    assert tracer.spans[2].attributes["workflow.node"] == "step_b"

    fail_tracer = _RecordingTracer()
    fail_mgr = SpanManager()
    fail_mgr.configure_tracer(fail_tracer)
    fail_wf = DynamicWorkflow("traced-fail")
    fail_wf.add_node("broken", handler=lambda _c: (_ for _ in ()).throw(RuntimeError("span-boom")))

    with pytest.raises(RuntimeError, match="span-boom"):
        await WorkflowEngine(span_manager=fail_mgr).execute_run(fail_wf)

    assert [s.name for s in fail_tracer.spans] == ["workflow.run", "workflow.node"]
    assert all(s.ended for s in fail_tracer.spans)
    assert len(fail_tracer.spans[0].exceptions) == 1
    assert len(fail_tracer.spans[1].exceptions) == 1
    assert fail_tracer.spans[0].attributes["workflow.status"] == "failed"
    assert fail_tracer.spans[1].attributes["error.type"] == "RuntimeError"


@pytest.mark.anyio
async def test_request_input_pause_in_routed_cycle_visit_two_no_rerun() -> None:
    """Resuming a non-rerun RequestInput on visit >= 2 in a routed cycle propagates to downstream nodes."""
    step_a_runs = 0
    step_b_seen: list[str] = []

    def _step_a(ctx: WorkflowContext) -> str:
        nonlocal step_a_runs
        step_a_runs += 1
        if ctx.visit_counts["step_a"] >= 2 and "pause-v2" not in ctx.resume_inputs:
            msg = "Confirm round 2"
            raise RequestInput(msg, interrupt_id="pause-v2", rerun_on_resume=False)
        return f"a-v{ctx.visit_counts['step_a']}"

    def _step_b(ctx: WorkflowContext) -> RouteDecision:
        val = str(ctx.node_outputs["step_a"])
        step_b_seen.append(val)
        if ctx.visit_counts["step_b"] == 1:
            return RouteDecision(routes="loop", output=f"b1:{val}")
        return RouteDecision(routes="done", output=f"b2:{val}")

    wf = DynamicWorkflow("cycle-pause-v2", max_visits=5)
    wf.add_node("step_a", handler=_step_a, loop_entry=True)
    wf.add_node("step_b", handler=_step_b, depends_on=["step_a"])
    wf.add_node("finish", handler=lambda c: f"final:{c.node_outputs['step_b']}")
    wf.add_routes("step_b", {"loop": "step_a", "done": "finish"})

    engine = WorkflowEngine()
    paused_ctx = await engine.execute_run(wf)
    assert paused_ctx.status == "paused"
    assert paused_ctx.visit_counts["step_a"] == 2
    assert paused_ctx.visit_counts["step_b"] == 1
    assert step_a_runs == 2
    assert step_b_seen == ["a-v1"]

    resumed_ctx = await engine.resume_run(wf, paused_ctx, inputs={"pause-v2": "a2-human"})
    assert resumed_ctx.status == "completed"
    assert step_a_runs == 2
    assert step_b_seen == ["a-v1", "a2-human"]
    assert resumed_ctx.visit_counts["step_b"] == 2
    assert resumed_ctx.node_outputs["finish"] == "final:b2:a2-human"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("run_a", "run_b", "expected_c_status"),
    [
        (True, False, "completed"),
        (False, True, "completed"),
        (False, False, "skipped"),
    ],
)
async def test_mixed_depends_on_and_unconditional_edge_skip_behavior(
    run_a: bool,
    run_b: bool,
    expected_c_status: str,
) -> None:
    """Nodes mixing depends_on and unconditional add_edge evaluate all unconditional predecessors."""
    wf = DynamicWorkflow("mixed-preds")
    wf.add_node("a", handler=lambda _c: "a-ok", condition=lambda _c: run_a)
    wf.add_node("b", handler=lambda _c: "b-ok", condition=lambda _c: run_b)
    wf.add_node("c", handler=lambda c: f"c:{c.node_outputs.get('a')}", depends_on=["a"])
    wf.add_edge("b", "c")

    ctx = await WorkflowEngine().execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.step_results["c"].status == expected_c_status


@pytest.mark.anyio
@pytest.mark.parametrize("allow_failed", [True, False])
@pytest.mark.parametrize(("dependency", "edge"), [("ok", "bad"), ("bad", "ok")])
async def test_join_handles_failed_branch_after_retries(allow_failed: bool, dependency: str, edge: str) -> None:
    """Only a tolerant join can continue when its upstream handler exhausts retries."""
    attempts = 0

    def fail(_: WorkflowContext) -> None:
        nonlocal attempts
        attempts += 1
        msg = "branch failed"
        raise ValueError(msg)

    wf = DynamicWorkflow("failed-branch")
    wf.add_node("ok", handler=lambda _: "good")
    wf.add_node("bad", handler=fail, retry=RetryConfig(max_attempts=2, initial_delay=0))
    wf.add_node(JoinNode(name="join", depends_on=(dependency,), allow_failed=allow_failed))
    wf.add_edge(edge, "join")
    wf.add_node("after", handler=lambda c: c["join"], depends_on=["join"])
    if not allow_failed:
        with pytest.raises(ValueError, match="branch failed"):
            await WorkflowEngine().execute_run(wf)
    else:
        ctx = await WorkflowEngine().execute_run(wf)
        assert ctx.status == "completed"
        assert ctx.step_results["bad"].status == "failed"
        assert ctx.step_results["bad"].error == "ValueError: branch failed"
        assert ctx.node_outputs["after"] == {"ok": "good"}
    assert attempts == 2


@pytest.mark.anyio
async def test_resume_delivers_route_completed_during_pause_once() -> None:
    """A running router can settle after a sibling requests input."""
    started = anyio.Event()
    release = anyio.Event()

    async def route(_: WorkflowContext) -> RouteDecision:
        started.set()
        await release.wait()
        return RouteDecision("yes", output="payload")

    async def ask(_: WorkflowContext) -> None:
        await started.wait()
        release.set()
        msg = "Continue?"
        raise RequestInput(msg)

    wf = DynamicWorkflow("late-route")
    wf.add_node("ask", handler=ask)
    wf.add_node("route", handler=route)
    wf.add_node("taken", handler=lambda c: c["route"])
    wf.add_node("other", handler=lambda _: "wrong branch")
    wf.add_routes("route", {"yes": "taken", DEFAULT_ROUTE: "other"})
    engine = WorkflowEngine()
    paused = await engine.execute_run(wf)
    assert paused.status == "paused"
    assert paused.node_outputs == {"route": "payload"}
    resumed = await engine.resume_run(wf, paused, inputs={"ask": True})
    assert resumed.status == "completed"
    assert resumed.node_outputs["taken"] == "payload"
    assert resumed.visit_counts == {"ask": 1, "route": 1, "taken": 1}
    assert resumed.step_results["other"].status == "skipped"


@pytest.mark.anyio
@pytest.mark.parametrize("input_key", ["nested", "approval-id"])
async def test_nested_rerun_resumes_child_without_replaying_completed_steps(input_key: str) -> None:
    """The resumed child sees its own interrupt and runs both downstream steps."""
    calls: list[str] = []

    def ask(ctx: WorkflowContext) -> str:
        calls.append(ctx.run_id)
        if "ask" not in ctx.resume_inputs:
            msg = "Approve?"
            raise RequestInput(msg, interrupt_id="approval-id", rerun_on_resume=True, response_schema=str)
        return str(ctx.resume_inputs["ask"])

    child = DynamicWorkflow("child")
    child.add_node("start", handler=lambda c: calls.append(c.run_id))
    child.add_node("ask", handler=ask, depends_on=["start"])
    child.add_node("finish", handler=lambda c: f"accepted:{c['ask']}", depends_on=["ask"])
    parent = DynamicWorkflow("parent")
    parent.add_node("nested", workflow=child)
    parent.add_node("after", handler=lambda c: c["nested"]["finish"], depends_on=["nested"])
    engine = WorkflowEngine()
    paused = await engine.execute_run(parent)
    assert paused.status == "paused"
    resumed = await engine.resume_run(parent, paused, inputs={input_key: "yes"})
    assert resumed.status == "completed"
    assert resumed.node_outputs["after"] == "accepted:yes"
    assert calls == [calls[0]] * 3


@pytest.mark.anyio
async def test_workflow_engine_forwards_default_runtime_hooks_to_node_agents() -> None:
    """WorkflowEngine._build_runtime_factory forwards default_runtime.hooks to per-node AgentRuntimes."""
    events: list[tuple[str, str]] = []

    class _RecordingHook(RuntimeHook):
        def before_run(self, ctx: HookContext) -> None:
            events.append(("before_run", ctx.agent.name))

        def after_run(self, ctx: HookContext, response: TurnResponse) -> None:
            del response
            events.append(("after_run", ctx.agent.name))

    default_agent = Agent(name="default_agent", model=MockModelClient())
    worker_agent = Agent(
        name="worker_agent",
        model=MockModelClient(responses=[[ModelDelta(event_type="delta", text="worker-done")]]),
    )
    default_rt = AgentRuntime(target=default_agent, hooks=[_RecordingHook()])

    wf = DynamicWorkflow("hook-forwarding")
    wf.add_node("work", agent=worker_agent, prompt=lambda _c: "go")

    ctx = await WorkflowEngine(default_runtime=default_rt).execute_run(wf)
    assert ctx.status == "completed"
    assert ctx.node_outputs["work"] == "worker-done"
    assert events == [("before_run", "worker_agent"), ("after_run", "worker_agent")]

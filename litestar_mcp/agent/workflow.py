"""In-process concurrent event-driven graph execution engine for multi-agent workflows."""

import inspect
import math
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import anyio
import msgspec

from litestar_mcp.agent.runtime import AgentRuntime, TurnCancelledError, TurnRequest
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.tools import Tool, tool

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from anyio.abc import TaskGroup
    from anyio.streams.memory import MemoryObjectSendStream

    from litestar_mcp.agent.classifiers._types import (
        Binary,
        Choice,
        Classifier,
        ClassifierResponse,
        Score,
    )
    from litestar_mcp.core.context import ToolContext
    from litestar_mcp.core.observability import SpanManager

DEFAULT_ROUTE: str = "__default__"

StepStatus = Literal["completed", "skipped", "failed", "paused", "cancelled"]
WorkflowStatus = Literal["running", "paused", "completed", "failed", "cancelled"]


@dataclass(slots=True)
class Edge:
    """Directed edge connecting two workflow nodes with an optional route label."""

    source: str
    """Name of the upstream source node."""
    target: str
    """Name of the downstream target node."""
    route: str | None = None
    """Optional route label matched against a routing node's decision (`None` for unconditional)."""


@dataclass(slots=True)
class RouteDecision:
    """Routing decision returned by a workflow node to activate selective outgoing edges."""

    routes: tuple[str, ...] | str
    """Selected route key or tuple of route keys."""
    output: Any = None
    """Optional unwrapped output value stored in step results and workflow context."""

    def __post_init__(self) -> None:
        if isinstance(self.routes, str):
            self.routes = (self.routes,)


@dataclass(slots=True)
class StepResult:
    """Result record for a single executed workflow step."""

    node_name: str
    """Name of the workflow node that produced this result."""
    output: Any
    """Value returned by the node handler or agent turn."""
    status: StepStatus = "completed"
    """Terminal execution status of the step (`completed`, `skipped`, `failed`, `paused`, or `cancelled`)."""
    error: str | None = None
    """Optional error message when `status` is `failed`."""


class RequestInput(Exception):  # noqa: N818
    """Exception raised by a workflow node to pause execution for human-in-the-loop input."""

    interrupt_id: str
    """Unique identifier for this interrupt request."""
    message: str
    """Human-readable prompt or instruction describing the requested input."""
    payload: dict[str, Any]
    """Arbitrary structured metadata attached to the interrupt request."""
    response_schema: type[Any] | None
    """Optional msgspec schema type used to validate supplied resume input."""
    rerun_on_resume: bool
    """When True, re-runs the interrupted node on resume; when False, uses the resume input as its output."""
    node_name: str | None
    """Name of the workflow node that raised this interrupt."""

    def __init__(
        self,
        message: str = "",
        *,
        interrupt_id: str | None = None,
        payload: dict[str, Any] | None = None,
        response_schema: type[Any] | None = None,
        rerun_on_resume: bool = False,
        node_name: str | None = None,
    ) -> None:
        """Initialize a RequestInput human-in-the-loop interrupt."""
        super().__init__(message)
        self.interrupt_id = interrupt_id if interrupt_id is not None else uuid4().hex
        self.message = message
        self.payload = dict(payload or {})
        self.response_schema = response_schema
        self.rerun_on_resume = rerun_on_resume
        self.node_name = node_name


@dataclass(frozen=True, slots=True)
class RetryConfig:
    """Per-node retry policy with exponential backoff and exception filtering."""

    max_attempts: int = 1
    """Maximum total execution attempts for a single node invocation (must be at least 1)."""
    initial_delay: float = 0.1
    """Initial delay in seconds before the first retry attempt."""
    backoff_factor: float = 2.0
    """Exponential multiplier applied to the retry delay after each failed attempt."""
    max_delay: float = 60.0
    """Maximum delay in seconds capping exponential backoff."""
    retry_on: tuple[type[Exception], ...] = (Exception,)
    """Tuple of exception classes eligible for retry."""
    retry_predicate: Callable[[Exception], bool] | None = None
    """Optional predicate evaluated against raised exceptions to permit or veto a retry."""

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            msg = "max_attempts must be an integer >= 1"
            raise ValueError(msg)
        if (
            isinstance(self.initial_delay, bool)
            or not isinstance(self.initial_delay, (int, float))
            or not math.isfinite(self.initial_delay)
            or self.initial_delay < 0.0
        ):
            msg = "initial_delay must be finite and >= 0.0"
            raise ValueError(msg)
        if (
            isinstance(self.backoff_factor, bool)
            or not isinstance(self.backoff_factor, (int, float))
            or not math.isfinite(self.backoff_factor)
            or self.backoff_factor < 1.0
        ):
            msg = "backoff_factor must be finite and >= 1.0"
            raise ValueError(msg)
        if (
            isinstance(self.max_delay, bool)
            or not isinstance(self.max_delay, (int, float))
            or not math.isfinite(self.max_delay)
            or self.max_delay < 0.0
        ):
            msg = "max_delay must be finite and >= 0.0"
            raise ValueError(msg)

    def should_retry(self, exc: Exception, attempt: int) -> bool:
        """Return True when a failed attempt qualifies for another retry."""
        if isinstance(exc, (RequestInput, TurnCancelledError, anyio.get_cancelled_exc_class())):
            return False
        if attempt >= self.max_attempts:
            return False
        if not isinstance(exc, self.retry_on):
            return False
        return self.retry_predicate is None or self.retry_predicate(exc)

    def get_retry_delay(self, attempt: int) -> float:
        """Compute the capped exponential backoff delay in seconds for the given attempt."""
        return float(min(self.max_delay, self.initial_delay * (self.backoff_factor ** max(0, attempt - 1))))


@dataclass(slots=True)
class WorkflowContext:
    """Execution context tracking state and step outputs across a workflow run."""

    run_id: str = field(default_factory=lambda: uuid4().hex)
    """Unique identifier for the workflow execution run."""
    state: dict[str, Any] = field(default_factory=dict)
    """Mutable shared state dictionary accessible to all workflow nodes."""
    node_outputs: dict[str, Any] = field(default_factory=dict)
    """Mapping of completed node names to their raw output values."""
    step_results: dict[str, StepResult] = field(default_factory=dict)
    """Mapping of executed node names to their `StepResult` records."""
    visit_counts: dict[str, int] = field(default_factory=dict)
    """Mapping of node names to execution visit counts during the current run."""
    status: WorkflowStatus = "running"
    """Lifecycle status of the workflow execution (`running`, `paused`, `completed`, `failed`, or `cancelled`)."""
    pending_interrupts: list[RequestInput] = field(default_factory=list)
    """Unresolved `RequestInput` interrupts awaiting human input before resuming execution."""
    resume_inputs: dict[str, Any] = field(default_factory=dict)
    """Validated inputs supplied to `resume_run` keyed by `interrupt_id` and unambiguous `node_name`."""
    cancel_event: anyio.Event | None = None
    """Optional cooperative cancellation signal checked by the scheduler and forwarded to agent turns."""
    tool_context: "ToolContext | None" = None
    """Optional `ToolContext` propagated to `ToolNode` and nested workflow executions."""
    paused_children: dict[str, "WorkflowContext"] = field(default_factory=dict, init=False, repr=False)
    """Paused child runs keyed by nested node name, retained only for interrupts that request a rerun."""
    _node_runner: "Callable[..., Awaitable[Any]] | None" = field(default=None, init=False, repr=False)
    _routed_activated: set[str] = field(default_factory=set, init=False, repr=False)
    _raw_outputs: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    _pending_resume_propagations: list[str] = field(default_factory=list, init=False, repr=False)

    def __getitem__(self, key: str) -> Any:
        if key in self.state:
            return self.state[key]
        return self.node_outputs[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.state[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve a value from workflow state or node outputs."""
        if key in self.state:
            return self.state[key]
        return self.node_outputs.get(key, default)

    async def run_node(
        self,
        node_or_name: "str | WorkflowNode",
        *,
        state_overrides: "dict[str, Any] | None" = None,
        use_as_output: bool = False,
    ) -> Any:
        """Dynamically execute a registered workflow node or ad-hoc WorkflowNode inside an active run.

        Args:
            node_or_name: Registered node name or standalone `WorkflowNode` instance to run.
            state_overrides: Optional temporary state keys overlaid for this invocation only.
            use_as_output: When True, returns the node output directly without writing `ctx.state[name]`.

        Returns:
            The unwrapped output produced by the executed node.

        Raises:
            RuntimeError: If called outside an active `WorkflowEngine` execution run.
            KeyError: If `node_or_name` is a string not present in the active workflow.
        """
        if self._node_runner is None:
            msg = "WorkflowContext.run_node requires an active WorkflowEngine run"
            raise RuntimeError(msg)
        return await self._node_runner(
            node_or_name,
            state_overrides=state_overrides,
            use_as_output=use_as_output,
        )

    def bind_node_runner(self, runner: "Callable[..., Awaitable[Any]] | None") -> None:
        """Bind or clear the active WorkflowEngine runner used by `run_node`."""
        self._node_runner = runner

    def fork_context(self, *, state: dict[str, Any], shared_visits: bool = False) -> "WorkflowContext":
        """Create an isolated child WorkflowContext inheriting runtime bindings and tool context."""
        child = WorkflowContext(
            run_id=self.run_id,
            state=state,
            node_outputs=dict(self.node_outputs),
            step_results=dict(self.step_results),
            visit_counts=self.visit_counts if shared_visits else dict(self.visit_counts),
            status=self.status,
            pending_interrupts=list(self.pending_interrupts),
            resume_inputs=dict(self.resume_inputs),
            cancel_event=self.cancel_event,
            tool_context=self.tool_context,
        )
        child.bind_node_runner(self._node_runner)
        return child

    def record_routed_target(self, target: str) -> None:
        """Record that a target node was activated by a routed edge."""
        self._routed_activated.add(target)

    def routed_targets(self) -> set[str]:
        """Return a copy of node names activated by routed edges."""
        return set(self._routed_activated)

    def record_raw_output(self, node_name: str, raw_output: Any) -> None:
        """Store the raw un-unwrapped output (including RouteDecision) for a completed node."""
        self._raw_outputs[node_name] = raw_output

    def get_raw_output(self, node_name: str, default: Any = None) -> Any:
        """Retrieve the raw output recorded for a node, falling back to default."""
        return self._raw_outputs.get(node_name, default)

    def queue_resume_propagation(self, node_name: str) -> None:
        """Queue a settled node for downstream propagation when execution resumes."""
        self._pending_resume_propagations.append(node_name)

    def consume_resume_propagations(self) -> list[str]:
        """Drain and return settled node names awaiting downstream propagation."""
        queued = list(self._pending_resume_propagations)
        self._pending_resume_propagations.clear()
        return queued


@dataclass(slots=True)
class WorkflowEvent:
    """Lifecycle event emitted during `WorkflowEngine.stream_run` execution."""

    event_type: Literal[
        "workflow_started",
        "node_started",
        "node_completed",
        "node_skipped",
        "node_retrying",
        "node_failed",
        "input_requested",
        "workflow_paused",
        "workflow_cancelled",
        "workflow_completed",
    ]
    """Discriminator identifying the workflow or node lifecycle event."""
    run_id: str
    """Unique identifier of the workflow execution run."""
    workflow_name: str
    """Name of the `DynamicWorkflow` emitting the event."""
    node_name: str | None = None
    """Optional node name associated with node-scoped events."""
    attempt: int | None = None
    """Optional 1-based attempt number for node execution events."""
    output: Any = None
    """Optional unwrapped node output for `node_completed` events."""
    error: str | None = None
    """Optional formatted error string for `node_retrying` or `node_failed` events."""
    interrupt: RequestInput | None = None
    """Optional `RequestInput` instance for `input_requested` events."""
    status: WorkflowStatus | None = None
    """Optional workflow lifecycle status for workflow-level events."""
    context: WorkflowContext | None = None
    """Final `WorkflowContext` attached to terminal `workflow_completed`, `workflow_paused`, and `workflow_cancelled` events."""


@dataclass(slots=True)
class WorkflowNode:
    """A single execution node within a DynamicWorkflow graph."""

    name: str
    """Unique node name within the workflow graph."""
    agent: Agent | None = None
    """Optional `Agent` executed when this node runs."""
    handler: Callable[..., Any] | Agent | None = None
    """Optional synchronous or asynchronous callable accepting `WorkflowContext`."""
    depends_on: tuple[str, ...] | Sequence[str] = ()
    """Names of upstream nodes that must settle before this node runs."""
    prompt: Callable[[WorkflowContext], str] | None = None
    """Optional callable building the prompt string for an `agent` node from `WorkflowContext`."""
    timeout_seconds: float = 300.0
    """Maximum execution time in seconds allowed for this node."""
    condition: Callable[[WorkflowContext], bool] | None = None
    """Optional predicate evaluated against `WorkflowContext`; when false, the node is skipped."""
    output_schema: type[Any] | None = None
    """Optional msgspec schema type used to validate this node's unwrapped output."""
    max_visits: int | None = None
    """Optional per-node maximum execution visits allowed in routed cycles."""
    loop_entry: bool = False
    """When True, schedules this node at workflow start even when it has incoming back-edges."""
    workflow: "DynamicWorkflow | None" = None
    """Optional nested sub-workflow executed when this node runs."""
    input_fn: "Callable[[WorkflowContext], dict[str, Any]] | None" = None
    """Optional callable mapping parent `WorkflowContext` to child `initial_state` for a nested workflow."""
    parallel_worker: bool = False
    """When True, runs this node concurrently across a sequence of resolved items."""
    max_parallel_workers: int | None = None
    """Optional positive concurrency limit bounding `parallel_worker` fan-out."""
    items_key: str | None = None
    """Optional state or node output key holding items for `parallel_worker` execution."""
    items_fn: "Callable[[WorkflowContext], Sequence[Any]] | None" = None
    """Optional callable resolving work items from `WorkflowContext` for `parallel_worker` execution."""
    retry: RetryConfig | None = None
    """Optional retry configuration applied to node failures without cancelling siblings."""

    def __post_init__(self) -> None:
        if isinstance(self.handler, Agent) and self.agent is None:
            object.__setattr__(self, "agent", self.handler)
            object.__setattr__(self, "handler", None)
        if not isinstance(self.depends_on, tuple):
            object.__setattr__(self, "depends_on", tuple(self.depends_on))
        _validate_max_parallel_workers(self.max_parallel_workers, self.name)

    @property
    def dependencies(self) -> list[str]:
        """Backward-compatible list representation of node dependencies."""
        return list(self.depends_on)


@dataclass
class JoinNode(WorkflowNode):
    """Barrier node merging outputs from upstream branches with configurable join semantics."""

    join_mode: Literal["all", "any"] = "all"
    """Barrier mode (`all` waits for all active branches; `any` fires on first completion)."""
    allow_failed: bool = False
    """When True, failed upstream dependencies do not cause this join node to skip."""


@dataclass
class ToolNode(WorkflowNode):
    """Workflow node executing a Tool or plain callable with WorkflowContext argument mapping."""

    tool: "Tool | Callable[..., Any] | None" = None
    """Target `Tool` instance or plain callable normalized into a `Tool`."""
    args_fn: "Callable[[WorkflowContext], dict[str, Any]] | None" = None
    """Optional callable building the argument dictionary from `WorkflowContext`."""
    input_key: str | None = None
    """Optional state or node output key containing a mapping of tool arguments."""

    def __post_init__(self) -> None:
        """Normalize base workflow node fields and wrap plain callables into a Tool."""
        WorkflowNode.__post_init__(self)
        raw_tool: Any = self.tool
        if raw_tool is not None and not isinstance(raw_tool, Tool):
            if not callable(raw_tool):
                msg = f"ToolNode '{self.name}' tool must be a Tool instance or callable"
                raise TypeError(msg)
            object.__setattr__(self, "tool", tool()(raw_tool))


@dataclass
class ClassifierNode(WorkflowNode):
    """Workflow node evaluating a Classifier and emitting a RouteDecision."""

    classifier: "Classifier | None" = None
    """Classifier instance invoked when this node executes."""
    questions: "Mapping[str, Choice | Binary | Score] | Callable[[WorkflowContext], Mapping[str, Choice | Binary | Score]]" = field(
        default_factory=dict
    )
    """Mapping of question names to schemas, or a callable building them from `WorkflowContext`."""
    text: "str | Callable[[WorkflowContext], str] | None" = None
    """Input text string or callable extracting input text from `WorkflowContext`."""
    route_question: str | None = None
    """Question key selected to derive the outgoing route when multiple questions exist."""
    route_fn: "Callable[[ClassifierResponse, WorkflowContext], str | Sequence[str]] | None" = None
    """Optional callable mapping `ClassifierResponse` and `WorkflowContext` to route key(s)."""
    threshold: float | None = None
    """Optional cutoff overriding `BinaryAnswer.passed` or thresholding `ScoreAnswer.score`."""
    answer_key: str | None = None
    """Optional `WorkflowContext.state` key where the `ClassifierResponse` is stored."""
    routes: "Mapping[str, str | Sequence[str]] | None" = None
    """Optional outgoing route mapping validated at build time and registered on the workflow."""

    def __post_init__(self) -> None:
        """Normalize base workflow node fields."""
        WorkflowNode.__post_init__(self)


class DynamicWorkflow:
    """Graph-based workflow connecting agents, handlers, join barriers, and routed edges."""

    name: str
    """Unique identifier name for the workflow definition."""
    nodes: dict[str, WorkflowNode]
    """Mapping of node names to their `WorkflowNode` definitions in the graph."""
    edges: list[Edge]
    """Ordered list of explicit directed edges registered on the workflow."""
    input_schema: type[Any] | None
    """Optional msgspec schema type validating `initial_state` when a run starts."""
    output_schema: type[Any] | None
    """Optional msgspec schema type validating final `ctx.state` upon completion."""
    max_visits: int
    """Default maximum execution visits per node for bounded routed cycles."""

    def __init__(
        self,
        name: str = "workflow",
        *,
        input_schema: type[Any] | None = None,
        output_schema: type[Any] | None = None,
        max_visits: int = 25,
    ) -> None:
        """Initialize DynamicWorkflow with optional schemas and cycle visit cap."""
        _validate_schema(input_schema, f"Workflow '{name}' input_schema")
        _validate_schema(output_schema, f"Workflow '{name}' output_schema")
        _validate_max_visits(max_visits, name, allow_none=False)
        self.name = name
        self.nodes = {}
        self.edges = []
        self.input_schema = input_schema
        self.output_schema = output_schema
        self.max_visits = max_visits

    def add_node(
        self,
        name_or_node: str | WorkflowNode,
        *,
        agent: Agent | None = None,
        handler: Callable[..., Any] | None = None,
        depends_on: tuple[str, ...] | list[str] | None = None,
        dependencies: tuple[str, ...] | list[str] | None = None,
        prompt: Callable[[WorkflowContext], str] | None = None,
        timeout_seconds: float = 300.0,
        condition: Callable[[WorkflowContext], bool] | None = None,
        output_schema: type[Any] | None = None,
        max_visits: int | None = None,
        loop_entry: bool = False,
        workflow: "DynamicWorkflow | None" = None,
        input_fn: "Callable[[WorkflowContext], dict[str, Any]] | None" = None,
        parallel_worker: bool = False,
        max_parallel_workers: int | None = None,
        items_key: str | None = None,
        items_fn: "Callable[[WorkflowContext], Sequence[Any]] | None" = None,
        retry: RetryConfig | None = None,
    ) -> "DynamicWorkflow":
        """Add a step or prebuilt WorkflowNode to the workflow."""
        if isinstance(name_or_node, WorkflowNode):
            node = name_or_node
            if node.name in self.nodes:
                msg = f"Node '{node.name}' already exists in workflow '{self.name}'"
                raise ValueError(msg)
            if node.workflow is self:
                msg = f"Node '{node.name}' cannot reference its own workflow recursively"
                raise ValueError(msg)
            if isinstance(node, ToolNode):
                if node.tool is None:
                    msg = f"ToolNode '{node.name}' requires a tool"
                    raise ValueError(msg)
            elif isinstance(node, ClassifierNode):
                if node.classifier is None:
                    msg = f"ClassifierNode '{node.name}' requires a classifier"
                    raise ValueError(msg)
            elif (
                not isinstance(node, JoinNode) and node.agent is None and node.handler is None and node.workflow is None
            ):
                msg = f"Node '{node.name}' requires either an agent or a handler"
                raise ValueError(msg)
            _validate_node_timeout(node.timeout_seconds, node.name)
            _validate_max_visits(node.max_visits, node.name)
            _validate_max_parallel_workers(node.max_parallel_workers, node.name)
            _validate_schema(node.output_schema, f"Node '{node.name}' output_schema")
            if isinstance(node, JoinNode) and node.join_mode not in ("all", "any"):
                msg = f"JoinNode '{node.name}' join_mode must be 'all' or 'any'"  # type: ignore[unreachable]
                raise ValueError(msg)
            self.nodes[node.name] = node
            if isinstance(node, ClassifierNode) and node.routes is not None:
                self.add_routes(node.name, node.routes)
            return self

        name = name_or_node
        if name in self.nodes:
            msg = f"Node '{name}' already exists in workflow '{self.name}'"
            raise ValueError(msg)
        if workflow is self:
            msg = f"Node '{name}' cannot reference its own workflow recursively"
            raise ValueError(msg)
        if agent is None and handler is None and workflow is None:
            msg = f"Node '{name}' requires either an agent or a handler"
            raise ValueError(msg)
        _validate_node_timeout(timeout_seconds, name)
        _validate_max_visits(max_visits, name)
        _validate_max_parallel_workers(max_parallel_workers, name)
        _validate_schema(output_schema, f"Node '{name}' output_schema")

        resolved_deps = tuple(depends_on if depends_on is not None else (dependencies or ()))
        node = WorkflowNode(
            name=name,
            agent=agent,
            handler=handler,
            depends_on=resolved_deps,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            condition=condition,
            output_schema=output_schema,
            max_visits=max_visits,
            loop_entry=loop_entry,
            workflow=workflow,
            input_fn=input_fn,
            parallel_worker=parallel_worker,
            max_parallel_workers=max_parallel_workers,
            items_key=items_key,
            items_fn=items_fn,
            retry=retry,
        )
        self.nodes[name] = node
        return self

    def add_edge(self, source: str, target: str, *, route: str | None = None) -> "DynamicWorkflow":
        """Register an explicit directed edge between two nodes with an optional route key."""
        self.edges.append(Edge(source=source, target=target, route=route))
        return self

    def add_routes(
        self,
        source: str,
        routes: Mapping[str, str | Sequence[str]],
        *,
        default: str | Sequence[str] | None = None,
    ) -> "DynamicWorkflow":
        """Register multiple routed edges from a source node and optional default route targets."""
        for route_key, targets in routes.items():
            if isinstance(targets, str):
                self.add_edge(source, targets, route=route_key)
            else:
                for target in targets:
                    self.add_edge(source, target, route=route_key)
        if default is not None:
            if isinstance(default, str):
                self.add_edge(source, default, route=DEFAULT_ROUTE)
            else:
                for target in default:
                    self.add_edge(source, target, route=DEFAULT_ROUTE)
        return self

    def get_ready_nodes(self, completed: set[str]) -> list[str]:
        """Return names of all nodes whose dependencies are satisfied and not yet completed."""
        ready: list[str] = []
        for name, node in self.nodes.items():
            if name in completed:
                continue
            if all(dep in completed for dep in node.depends_on):
                ready.append(name)
        return ready


def should_skip(node: WorkflowNode, ctx: WorkflowContext, *, predecessors: Sequence[str] | None = None) -> bool:
    """Determine whether a workflow node should be skipped due to condition or upstream status.

    Args:
        node: WorkflowNode to evaluate.
        ctx: Current WorkflowContext.
        predecessors: Effective unconditional predecessors, including explicit graph edges.
            Defaults to the node's declared dependencies.

    Returns:
        True if the node should be skipped, False otherwise.
    """
    if node.condition is not None and not node.condition(ctx):
        return True
    return _should_skip_predecessors(node, ctx, node.depends_on if predecessors is None else predecessors)


async def run_workflow_node(
    node: WorkflowNode,
    ctx: WorkflowContext,
    runtime_factory: Callable[[Agent], AgentRuntime] | None = None,
    *,
    workflow: DynamicWorkflow | None = None,
) -> Any:
    """Execute a single workflow node, tool, classifier, parallel fan-out, nested workflow, or JoinNode.

    Args:
        node: The WorkflowNode definition to execute.
        ctx: Current WorkflowContext.
        runtime_factory: Optional factory callable returning an AgentRuntime for an Agent.
        workflow: Parent graph for explicit join inputs and classifier routes.

    Returns:
        The output produced by the node's target.

    Raises:
        RuntimeError: If the node has no executable target.
    """
    return await _execute_node_impl(node, ctx, runtime_factory=runtime_factory, workflow=workflow)


async def _execute_node_impl(
    node: WorkflowNode,
    ctx: WorkflowContext,
    *,
    runtime_factory: Callable[[Agent], AgentRuntime] | None = None,
    engine: "WorkflowEngine | None" = None,
    workflow: DynamicWorkflow | None = None,
) -> Any:
    """Execute a workflow node, handling parallel_worker fan-out when enabled."""
    if node.parallel_worker:
        return await _run_parallel_worker(
            node,
            ctx,
            runtime_factory=runtime_factory,
            engine=engine,
            workflow=workflow,
        )
    return await _execute_single_node_target(
        node,
        ctx,
        runtime_factory=runtime_factory,
        engine=engine,
        workflow=workflow,
    )


async def _execute_single_node_target(
    node: WorkflowNode,
    ctx: WorkflowContext,
    *,
    runtime_factory: Callable[[Agent], AgentRuntime] | None = None,
    engine: "WorkflowEngine | None" = None,
    workflow: DynamicWorkflow | None = None,
) -> Any:
    """Execute the underlying target of a single workflow node without parallel_worker fan-out."""
    if isinstance(node, ToolNode):
        return await _run_tool_node(node, ctx)
    if isinstance(node, ClassifierNode):
        return await _run_classifier_node(node, ctx, workflow=workflow)
    if node.workflow is not None:
        return await _run_nested_workflow(node, ctx, engine=engine)
    if node.handler is not None and callable(node.handler):
        res = node.handler(ctx)
        return await res if inspect.isawaitable(res) else res
    if node.agent is not None:
        return await _run_agent_node(node, ctx, runtime_factory=runtime_factory)
    if isinstance(node, JoinNode):
        inputs = list(node.depends_on)
        if workflow is not None and workflow.nodes.get(node.name) is node:
            inputs.extend(edge.source for edge in workflow.edges if edge.target == node.name and edge.route is None)
        return {dep: ctx.node_outputs[dep] for dep in inputs if dep in ctx.node_outputs}

    msg = f"Node '{node.name}' has no executable target"
    raise RuntimeError(msg)


async def _run_agent_node(
    node: WorkflowNode,
    ctx: WorkflowContext,
    runtime_factory: Callable[[Agent], AgentRuntime] | None = None,
) -> Any:
    """Execute an agent-backed WorkflowNode using an existing or newly created AgentRuntime."""
    if node.agent is None:
        msg = f"Node '{node.name}' has no agent target"
        raise RuntimeError(msg)
    runtime = runtime_factory(node.agent) if runtime_factory is not None else AgentRuntime(target=node.agent)
    if node.prompt is not None:
        prompt_input = node.prompt(ctx)
    else:
        upstream_parts = [
            str(ctx.node_outputs[dep])
            for dep in node.depends_on
            if dep in ctx.node_outputs and ctx.node_outputs[dep] is not None
        ]
        prompt_input = "\n\n".join(upstream_parts) if upstream_parts else str(ctx.get("input") or "")

    req = TurnRequest(
        session_id=f"{ctx.run_id}:{node.name}",
        turn_id=node.name,
        user_message=prompt_input,
        cancel_event=ctx.cancel_event,
    )
    turn_res = await runtime.run_turn(req)
    return turn_res.content


async def _run_tool_node(node: ToolNode, ctx: WorkflowContext) -> Any:
    """Resolve tool arguments from WorkflowContext and execute a ToolNode."""
    if node.tool is None:
        msg = f"ToolNode '{node.name}' has no executable tool"
        raise RuntimeError(msg)
    resolved_tool = node.tool if isinstance(node.tool, Tool) else tool()(node.tool)

    args: dict[str, Any] = {}
    if node.args_fn is not None:
        raw_args: Any = node.args_fn(ctx)
        if inspect.isawaitable(raw_args):
            raw_args = await raw_args
        if not isinstance(raw_args, Mapping):
            msg = f"ToolNode '{node.name}' args_fn must return a mapping"
            raise TypeError(msg)
        args = dict(raw_args)
    else:
        mapped: Mapping[str, Any] | None = None
        if node.input_key is not None:
            candidate = ctx.get(node.input_key)
            if isinstance(candidate, Mapping):
                mapped = candidate
        if mapped is not None:
            args = dict(mapped)
        else:
            props = resolved_tool.input_schema.get("properties")
            if isinstance(props, Mapping):
                for prop_name in props:
                    if prop_name in ctx.state:
                        args[prop_name] = ctx.state[prop_name]
                    elif prop_name in ctx.node_outputs:
                        args[prop_name] = ctx.node_outputs[prop_name]

    return await resolved_tool.execute(args, context=ctx.tool_context)


async def _run_classifier_node(
    node: ClassifierNode,
    ctx: WorkflowContext,
    *,
    workflow: DynamicWorkflow | None = None,
) -> RouteDecision:
    """Evaluate a ClassifierNode against resolved text/questions and return a RouteDecision."""
    if node.classifier is None:
        msg = f"ClassifierNode '{node.name}' has no classifier"
        raise RuntimeError(msg)

    if callable(node.text):
        resolved_text = node.text(ctx)
        if inspect.isawaitable(resolved_text):
            resolved_text = await resolved_text
        input_text = str(resolved_text)
    elif isinstance(node.text, str):
        input_text = node.text
    else:
        upstream_parts = [
            str(ctx.node_outputs[dep])
            for dep in node.depends_on
            if dep in ctx.node_outputs and ctx.node_outputs[dep] is not None
        ]
        if upstream_parts:
            input_text = "\n\n".join(upstream_parts)
        elif ctx.get("input") is not None:
            input_text = str(ctx.get("input"))
        elif ctx.node_outputs:
            input_text = "\n\n".join(str(v) for v in ctx.node_outputs.values() if v is not None)
        else:
            input_text = ""

    raw_questions = node.questions(ctx) if callable(node.questions) else node.questions
    if inspect.isawaitable(raw_questions):
        raw_questions = await raw_questions
    if not isinstance(raw_questions, Mapping) or not raw_questions:
        msg = f"ClassifierNode '{node.name}' requires at least one question"
        raise ValueError(msg)
    resolved_questions = dict(raw_questions)

    response = await node.classifier.classify(input_text, resolved_questions)
    if node.answer_key is not None:
        ctx.state[node.answer_key] = response

    selected_routes = _resolve_classifier_routes(node, ctx, response, resolved_questions, workflow=workflow)
    return RouteDecision(routes=selected_routes, output=response)


def _resolve_classifier_routes(
    node: ClassifierNode,
    ctx: WorkflowContext,
    response: "ClassifierResponse",
    resolved_questions: "Mapping[str, Choice | Binary | Score]",
    *,
    workflow: DynamicWorkflow | None = None,
) -> tuple[str, ...]:
    """Derive outgoing route labels from a ClassifierResponse."""
    if node.route_fn is not None:
        raw_routes: Any = node.route_fn(response, ctx)
        if isinstance(raw_routes, str):
            return (raw_routes,)
        if isinstance(raw_routes, Sequence) and not isinstance(raw_routes, (bytes, bytearray)):
            return tuple(str(r) for r in raw_routes)
        msg = f"ClassifierNode '{node.name}' route_fn must return a str or Sequence[str]"
        raise TypeError(msg)

    q_key = _select_route_question(node, resolved_questions)
    answer = response.get(q_key)
    return _route_from_classifier_answer(node, q_key, answer, workflow=workflow)


def _select_route_question(
    node: ClassifierNode,
    resolved_questions: "Mapping[str, Choice | Binary | Score]",
) -> str:
    """Resolve which question key governs routing on a ClassifierNode."""
    if node.route_question is not None:
        q_key = node.route_question
    elif len(resolved_questions) == 1:
        q_key = next(iter(resolved_questions))
    else:
        msg = f"ClassifierNode '{node.name}' has multiple questions; specify route_question or route_fn"
        raise ValueError(msg)

    if q_key not in resolved_questions:
        msg = f"ClassifierNode '{node.name}' route_question '{q_key}' is not in resolved questions"
        raise ValueError(msg)
    return q_key


def _route_from_classifier_answer(
    node: ClassifierNode,
    q_key: str,
    answer: Any,
    *,
    workflow: DynamicWorkflow | None = None,
) -> tuple[str, ...]:
    """Convert a single classifier answer struct into route labels or fall back to DEFAULT_ROUTE."""
    from litestar_mcp.agent.classifiers._types import BinaryAnswer, ChoiceAnswer, ScoreAnswer

    route: tuple[str, ...] | None = None
    if isinstance(answer, ChoiceAnswer):
        route = (answer.choice,)
    elif isinstance(answer, BinaryAnswer):
        passed = (answer.probability >= node.threshold) if node.threshold is not None else answer.passed
        route = ("true" if passed else "false",)
    elif isinstance(answer, ScoreAnswer):
        if node.threshold is not None:
            route = ("true" if answer.score >= node.threshold else "false",)
        else:
            route = (str(answer.score),)
    if route is not None:
        return route

    has_default = (node.routes is not None and DEFAULT_ROUTE in node.routes) or (
        workflow is not None and any(e.source == node.name and e.route == DEFAULT_ROUTE for e in workflow.edges)
    )
    if has_default:
        return (DEFAULT_ROUTE,)

    reason = getattr(answer, "reason", None)
    if reason is not None:
        msg = f"ClassifierNode '{node.name}' refused question '{q_key}': {reason}"
        raise RuntimeError(msg)
    msg = f"ClassifierNode '{node.name}' received unroutable answer {type(answer).__name__} for '{q_key}'"
    raise RuntimeError(msg)


async def _run_nested_workflow(
    node: WorkflowNode,
    ctx: WorkflowContext,
    engine: "WorkflowEngine | None" = None,
) -> dict[str, Any]:
    """Execute a nested DynamicWorkflow node and return its final state dictionary."""
    if node.workflow is None:
        msg = f"Node '{node.name}' has no nested workflow"
        raise RuntimeError(msg)
    target_engine = engine if engine is not None else WorkflowEngine()
    child_ctx = ctx.paused_children.pop(node.name, None)
    if child_ctx is None:
        if node.input_fn is None:
            child_state = dict(ctx.state)
        else:
            raw_state = node.input_fn(ctx)
            if inspect.isawaitable(raw_state):
                raw_state = await raw_state
            child_state = dict(raw_state)
        child_ctx = await target_engine.execute_run(
            node.workflow,
            initial_state=child_state,
            tool_context=ctx.tool_context,
            cancel_event=ctx.cancel_event,
        )
    else:
        interrupt_id = child_ctx.pending_interrupts[0].interrupt_id
        child_ctx = await target_engine.resume_run(
            node.workflow,
            child_ctx,
            inputs={interrupt_id: ctx.resume_inputs[interrupt_id]},
            cancel_event=ctx.cancel_event,
        )
    if child_ctx.status == "paused" and child_ctx.pending_interrupts:
        intr = child_ctx.pending_interrupts[0]
        if intr.rerun_on_resume:
            ctx.paused_children[node.name] = child_ctx
        raise RequestInput(
            intr.message,
            interrupt_id=intr.interrupt_id,
            payload=intr.payload,
            response_schema=intr.response_schema,
            rerun_on_resume=intr.rerun_on_resume,
            node_name=node.name,
        )
    if child_ctx.status == "cancelled":
        msg = f"Nested workflow '{node.workflow.name}' was cancelled"
        raise TurnCancelledError(msg)
    return dict(child_ctx.state)


async def _run_parallel_worker(
    node: WorkflowNode,
    ctx: WorkflowContext,
    *,
    runtime_factory: Callable[[Agent], AgentRuntime] | None = None,
    engine: "WorkflowEngine | None" = None,
    workflow: DynamicWorkflow | None = None,
) -> list[Any]:
    """Execute a workflow node concurrently across resolved items, preserving input order."""
    if node.items_fn is not None:
        raw_items = node.items_fn(ctx)
        if inspect.isawaitable(raw_items):
            raw_items = await raw_items
        items: Any = raw_items
    elif node.items_key is not None:
        items = ctx.get(node.items_key)
    elif len(node.depends_on) == 1:
        items = ctx.node_outputs.get(node.depends_on[0])
    elif len(node.depends_on) > 1:
        msg = f"parallel_worker node '{node.name}' with multiple dependencies requires items_fn or items_key"
        raise ValueError(msg)
    else:
        items = ctx.get("items")

    if isinstance(items, (str, bytes, bytearray)) or not isinstance(items, Sequence):
        msg = f"parallel_worker node '{node.name}' items must be a non-string Sequence, got {type(items).__name__}"
        raise TypeError(msg)

    item_list = list(items)
    if not item_list:
        return []

    results: list[Any] = [None] * len(item_list)
    limiter = anyio.CapacityLimiter(node.max_parallel_workers) if node.max_parallel_workers is not None else None

    async def _run_item(idx: int, item: Any) -> None:
        item_ctx = ctx.fork_context(state={**ctx.state, "item": item, "item_index": idx})
        async with limiter if limiter is not None else nullcontext():
            results[idx] = await _execute_single_node_target(
                node,
                item_ctx,
                runtime_factory=runtime_factory,
                engine=engine,
                workflow=workflow,
            )

    try:
        async with anyio.create_task_group() as tg:
            for idx, item in enumerate(item_list):
                tg.start_soon(_run_item, idx, item)
    except BaseException as exc:
        unwrapped = _unwrap_single_exception(exc)
        if unwrapped is not exc:
            raise unwrapped from exc
        raise

    return results


class WorkflowEngine:
    """Concurrent in-process event-driven graph execution engine for DynamicWorkflow."""

    default_runtime: AgentRuntime | None
    """Optional default `AgentRuntime` used to execute agent-backed workflow nodes."""
    span_manager: "SpanManager | None"
    """Optional `SpanManager` recording `workflow.run` and `workflow.node` OpenTelemetry spans."""

    def __init__(
        self,
        default_runtime: AgentRuntime | None = None,
        *,
        span_manager: "SpanManager | None" = None,
    ) -> None:
        """Initialize WorkflowEngine with optional default AgentRuntime and SpanManager."""
        self.default_runtime = default_runtime
        self.span_manager = (
            span_manager
            if span_manager is not None
            else (default_runtime.span_manager if default_runtime is not None else None)
        )

    def _build_runtime_factory(self) -> Callable[[Agent], AgentRuntime] | None:
        default_rt = self.default_runtime
        if default_rt is None:
            return None

        def _resolve_runtime(agent: Agent) -> AgentRuntime:
            if agent is default_rt.target:
                return default_rt
            return AgentRuntime(
                target=agent,
                default_model=default_rt.default_model,
                budget=default_rt.budget,
                sessions=default_rt.sessions,
                span_manager=default_rt.span_manager,
                compaction_hook=default_rt.compaction_hook,
                hooks=default_rt.hooks,
                stream_buffer=default_rt.stream_buffer,
            )

        return _resolve_runtime

    async def execute_node(
        self,
        workflow: DynamicWorkflow,
        node_name: str,
        context_or_state: WorkflowContext | dict[str, Any],
    ) -> Any:
        """Execute a single workflow node against current workflow context or state."""
        node = workflow.nodes[node_name]
        ctx = (
            context_or_state
            if isinstance(context_or_state, WorkflowContext)
            else WorkflowContext(state=context_or_state, node_outputs=context_or_state)
        )

        if should_skip(node, ctx, predecessors=_build_graph_index(workflow).uncond_preds[node_name]):
            ctx.step_results[node_name] = StepResult(node_name=node_name, output=None, status="skipped")
            return None

        _advance_node_visit(workflow, ctx, node_name, node=node)

        runtime_factory = self._build_runtime_factory()
        with anyio.fail_after(node.timeout_seconds):
            return await _execute_node_impl(
                node,
                ctx,
                runtime_factory=runtime_factory,
                engine=self,
                workflow=workflow,
            )

    @staticmethod
    def validate_dependencies(workflow: DynamicWorkflow) -> None:
        """Validate node references, schemas, visit bounds, entry nodes, nested workflows, and cycle rules."""
        _validate_dependencies_recursive(workflow, frozenset())

    def _create_node_runner(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
    ) -> "Callable[..., Awaitable[Any]]":
        """Build the in-flight dynamic `ctx.run_node` callback bound to an active run."""

        async def _node_runner(
            node_or_name: "str | WorkflowNode",
            *,
            state_overrides: "dict[str, Any] | None" = None,
            use_as_output: bool = False,
        ) -> Any:
            if isinstance(node_or_name, str):
                target_name = node_or_name
                target_node = workflow.nodes[target_name]
                is_adhoc_conflict = False
            else:
                target_node = node_or_name
                target_name = target_node.name
                is_adhoc_conflict = not target_name or (
                    target_name in workflow.nodes and workflow.nodes[target_name] is not target_node
                )
            exec_ctx = (
                ctx.fork_context(state={**ctx.state, **state_overrides}, shared_visits=True)
                if state_overrides is not None
                else ctx
            )

            if not is_adhoc_conflict:
                _advance_node_visit(workflow, ctx, target_name, node=target_node)

            runtime_factory = self._build_runtime_factory()
            with anyio.fail_after(target_node.timeout_seconds):
                raw_out = await _execute_node_impl(
                    target_node,
                    exec_ctx,
                    runtime_factory=runtime_factory,
                    engine=self,
                    workflow=workflow,
                )

            unwrapped = raw_out.output if isinstance(raw_out, RouteDecision) else raw_out
            _validate_node_output(target_node, unwrapped)

            if not is_adhoc_conflict:
                ctx.step_results[target_name] = StepResult(
                    node_name=target_name,
                    output=unwrapped,
                    status="completed",
                )
                ctx.node_outputs[target_name] = unwrapped
                if not use_as_output:
                    ctx.state[target_name] = unwrapped

            return unwrapped

        return _node_runner

    async def execute_run(
        self,
        workflow: DynamicWorkflow,
        initial_state: dict[str, Any] | None = None,
        *,
        tool_context: "ToolContext | None" = None,
        cancel_event: anyio.Event | None = None,
    ) -> WorkflowContext:
        """Execute workflow via an event-driven edge scheduler supporting routing and cycles."""
        return await self._execute_run_internal(
            workflow,
            initial_state=initial_state,
            tool_context=tool_context,
            cancel_event=cancel_event,
        )

    async def resume_run(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        *,
        inputs: dict[str, Any] | None = None,
        cancel_event: anyio.Event | None = None,
    ) -> WorkflowContext:
        """Resume a paused WorkflowContext using human-in-the-loop inputs."""
        if ctx.status != "paused":
            msg = f"Cannot resume workflow '{workflow.name}' from status '{ctx.status}' (expected 'paused')"
            raise ValueError(msg)

        if cancel_event is not None:
            ctx.cancel_event = cancel_event

        self.validate_dependencies(workflow)
        _apply_resume_inputs(workflow, ctx, inputs)
        if ctx.pending_interrupts:
            ctx.status = "paused"
            return ctx

        return await self._run_with_span(workflow, ctx, is_resume=True, event_send=None)

    async def stream_run(
        self,
        workflow: DynamicWorkflow,
        initial_state: dict[str, Any] | None = None,
        *,
        tool_context: "ToolContext | None" = None,
        cancel_event: anyio.Event | None = None,
    ) -> AsyncIterator[WorkflowEvent]:
        """Execute a workflow and stream ordered WorkflowEvent lifecycle events."""
        send_stream, receive_stream = anyio.create_memory_object_stream[WorkflowEvent](max_buffer_size=math.inf)
        captured_exc: BaseException | None = None
        cancelled_exc_cls = anyio.get_cancelled_exc_class()

        async def _producer() -> None:
            nonlocal captured_exc
            try:
                await self._execute_run_internal(
                    workflow,
                    initial_state=initial_state,
                    tool_context=tool_context,
                    cancel_event=cancel_event,
                    event_send=send_stream,
                )
            except BaseException as exc:
                if isinstance(exc, cancelled_exc_cls):
                    raise
                captured_exc = exc
            finally:
                send_stream.close()

        closed_early = False
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_producer)
                try:
                    async for event in receive_stream:
                        yield event
                except GeneratorExit:
                    closed_early = True
                    tg.cancel_scope.cancel()
                finally:
                    tg.cancel_scope.cancel()
            if closed_early:
                return
            if captured_exc is not None:
                raise captured_exc
        finally:
            send_stream.close()
            receive_stream.close()

    async def _execute_run_internal(
        self,
        workflow: DynamicWorkflow,
        *,
        initial_state: dict[str, Any] | None = None,
        tool_context: "ToolContext | None" = None,
        cancel_event: anyio.Event | None = None,
        event_send: "MemoryObjectSendStream[WorkflowEvent] | None" = None,
    ) -> WorkflowContext:
        raw_state = dict(initial_state or {})
        _validate_initial_state(workflow, raw_state)
        ctx = WorkflowContext(state=raw_state, tool_context=tool_context, cancel_event=cancel_event)
        self.validate_dependencies(workflow)
        return await self._run_with_span(workflow, ctx, is_resume=False, event_send=event_send)

    async def _run_with_span(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        *,
        is_resume: bool,
        event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    ) -> WorkflowContext:
        span_mgr = self.span_manager
        _set_workflow_status(ctx, "running")
        run_span = (
            span_mgr.start_span(
                "workflow.run",
                {
                    "workflow.name": workflow.name,
                    "workflow.run_id": ctx.run_id,
                    "workflow.status": "running",
                },
            )
            if span_mgr is not None
            else None
        )
        run_error: Exception | None = None
        try:
            with span_mgr.use(run_span) if span_mgr is not None else nullcontext():
                _emit_workflow_event(
                    event_send,
                    WorkflowEvent(
                        event_type="workflow_started",
                        run_id=ctx.run_id,
                        workflow_name=workflow.name,
                        status="running",
                    ),
                )
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    ctx.status = "cancelled"
                    _emit_terminal_workflow_event(event_send, workflow, ctx, "workflow_cancelled")
                    return ctx

                if not workflow.nodes:
                    ctx.status = "completed"
                    _validate_workflow_output(workflow, ctx)
                    _emit_terminal_workflow_event(event_send, workflow, ctx, "workflow_completed")
                    return ctx

                final_status = await self._run_scheduler_loop(workflow, ctx, is_resume=is_resume, event_send=event_send)

                if final_status == "paused":
                    _emit_terminal_workflow_event(event_send, workflow, ctx, "workflow_paused")
                    return ctx

                if final_status == "cancelled" or (ctx.cancel_event is not None and ctx.cancel_event.is_set()):
                    ctx.status = "cancelled"
                    _emit_terminal_workflow_event(event_send, workflow, ctx, "workflow_cancelled")
                    return ctx

                ctx.status = "completed"
                _validate_workflow_output(workflow, ctx)
                _emit_terminal_workflow_event(event_send, workflow, ctx, "workflow_completed")
                return ctx
        except Exception as exc:
            run_error = exc
            if ctx.status == "running":
                ctx.status = "failed"
            raise
        finally:
            if span_mgr is not None:
                if run_span is not None and callable(getattr(run_span, "set_attribute", None)):
                    with suppress(AttributeError, TypeError, ValueError, RuntimeError):
                        run_span.set_attribute("workflow.status", ctx.status)
                span_mgr.end_span(run_span, error=run_error)

    async def _run_scheduler_loop(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        *,
        is_resume: bool,
        event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    ) -> WorkflowStatus:
        ctx.bind_node_runner(self._create_node_runner(workflow, ctx))
        index = _build_graph_index(workflow)
        send_channel, receive_channel = anyio.create_memory_object_stream[str](max_buffer_size=math.inf)

        def _emit(event: WorkflowEvent) -> None:
            _emit_workflow_event(event_send, event)

        scheduler = _GraphScheduler(
            workflow=workflow,
            ctx=ctx,
            index=index,
            send_channel=send_channel,
            emit=_emit,
        )

        try:
            with send_channel, receive_channel:
                if is_resume:
                    _seed_resumed_scheduler(workflow, ctx, index, scheduler)
                else:
                    for entry in index.entry_nodes:
                        scheduler.enqueue(entry)

                try:
                    async with anyio.create_task_group() as tg:

                        async def _worker(node_name: str) -> None:
                            await self._run_scheduled_worker(
                                workflow,
                                ctx,
                                scheduler,
                                tg,
                                node_name,
                                event_send=event_send,
                            )

                        try:
                            with anyio.fail_after(3600.0):
                                async for next_node in receive_channel:
                                    tg.start_soon(_worker, next_node)
                        except TimeoutError as exc:
                            unresolved = set(workflow.nodes.keys()) - set(ctx.step_results.keys())
                            msg = f"Workflow stalled: circular or unresolved dependencies in {unresolved}"
                            raise RuntimeError(msg) from exc
                except BaseException as exc:
                    unwrapped = _unwrap_single_exception(exc)
                    if unwrapped is not exc:
                        raise unwrapped from exc
                    raise
        finally:
            ctx.bind_node_runner(None)

        return ctx.status

    async def _run_scheduled_worker(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        scheduler: "_GraphScheduler",
        tg: "TaskGroup",
        node_name: str,
        *,
        event_send: "MemoryObjectSendStream[WorkflowEvent] | None" = None,
    ) -> None:
        """Execute one scheduled node with retries, HITL pause, cancellation, and tracing."""
        if ctx.status == "paused":
            scheduler.finish_node(node_name, settled=False)
            return
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            ctx.status = "cancelled"
            scheduler.finish_node(node_name, settled=False)
            tg.cancel_scope.cancel()
            return

        node = workflow.nodes[node_name]
        if should_skip(node, ctx, predecessors=scheduler.index.uncond_preds[node_name]):
            scheduler.mark_skipped_record(node_name)
            scheduler.finish_node(node_name)
            return

        try:
            _advance_node_visit(workflow, ctx, node_name)
        except Exception as exc:
            _record_node_failure(ctx, workflow, node_name, exc, 1, event_send)
            tg.cancel_scope.cancel()
            raise

        await self._execute_node_with_retries(
            workflow,
            ctx,
            scheduler,
            tg,
            node,
            event_send=event_send,
        )

    async def _execute_attempt_with_span(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        node: WorkflowNode,
        attempt: int,
        runtime_factory: Callable[[Agent], AgentRuntime] | None,
    ) -> tuple[Any, Any]:
        node_span = (
            self.span_manager.start_span(
                "workflow.node",
                {"workflow.name": workflow.name, "workflow.node": node.name, "workflow.attempt": attempt},
            )
            if self.span_manager is not None
            else None
        )
        try:
            with self.span_manager.use(node_span) if self.span_manager is not None else nullcontext():
                with anyio.fail_after(node.timeout_seconds):
                    out = await _execute_node_impl(
                        node,
                        ctx,
                        runtime_factory=runtime_factory,
                        engine=self,
                        workflow=workflow,
                    )
                unwrapped_out = out.output if isinstance(out, RouteDecision) else out
                _validate_node_output(node, unwrapped_out)
        except RequestInput:
            if self.span_manager is not None:
                self.span_manager.end_span(node_span)
            raise
        except TurnCancelledError as exc:
            if self.span_manager is not None:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    self.span_manager.end_span(node_span)
                else:
                    self.span_manager.end_span(node_span, error=exc)
            raise
        except Exception as exc:
            if self.span_manager is not None:
                self.span_manager.end_span(node_span, error=exc)
            raise
        if self.span_manager is not None:
            self.span_manager.end_span(node_span)
        return out, unwrapped_out

    async def _execute_node_with_retries(
        self,
        workflow: DynamicWorkflow,
        ctx: WorkflowContext,
        scheduler: "_GraphScheduler",
        tg: "TaskGroup",
        node: WorkflowNode,
        *,
        event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    ) -> None:
        node_name = node.name
        retry = node.retry
        max_attempts = retry.max_attempts if retry is not None else 1
        runtime_factory = self._build_runtime_factory()

        _emit_workflow_event(
            event_send,
            WorkflowEvent(
                event_type="node_started",
                run_id=ctx.run_id,
                workflow_name=workflow.name,
                node_name=node_name,
                attempt=1,
            ),
        )

        for attempt in range(1, max_attempts + 1):
            if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                _record_node_cancelled(ctx, node_name)
                tg.cancel_scope.cancel()
                return

            try:
                out, unwrapped_out = await self._execute_attempt_with_span(
                    workflow,
                    ctx,
                    node,
                    attempt,
                    runtime_factory,
                )
            except RequestInput as exc:
                _record_node_pause(ctx, workflow, node_name, exc, attempt, event_send)
                scheduler.finish_node(node_name, settled=False)
                return
            except TurnCancelledError as exc:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    _record_node_cancelled(ctx, node_name)
                    tg.cancel_scope.cancel()
                    return
                _record_node_failure(ctx, workflow, node_name, exc, attempt, event_send)
                tg.cancel_scope.cancel()
                raise
            except Exception as exc:
                if retry is not None and retry.should_retry(exc, attempt):
                    _emit_workflow_event(
                        event_send,
                        WorkflowEvent(
                            event_type="node_retrying",
                            run_id=ctx.run_id,
                            workflow_name=workflow.name,
                            node_name=node_name,
                            attempt=attempt,
                            error=f"{type(exc).__name__}: {exc}",
                        ),
                    )
                    if await _sleep_or_cancel(retry.get_retry_delay(attempt), ctx.cancel_event):
                        _record_node_cancelled(ctx, node_name)
                        tg.cancel_scope.cancel()
                        return
                    continue
                tolerated = _tolerates_failure(workflow, scheduler.index, node_name)
                _record_node_failure(ctx, workflow, node_name, exc, attempt, event_send, tolerated=tolerated)
                if tolerated:
                    scheduler.finish_node(node_name)
                    return
                tg.cancel_scope.cancel()
                raise

            _record_node_completion(ctx, workflow, node_name, out, unwrapped_out, attempt, event_send)
            scheduler.finish_node(node_name)
            return

    async def run(
        self,
        workflow: DynamicWorkflow,
        initial_state: dict[str, Any] | None = None,
        *,
        tool_context: "ToolContext | None" = None,
        cancel_event: anyio.Event | None = None,
    ) -> dict[str, Any]:
        """Execute the workflow to completion and return the final state dictionary."""
        ctx = await self.execute_run(
            workflow,
            initial_state=initial_state,
            tool_context=tool_context,
            cancel_event=cancel_event,
        )
        return ctx.state


def _iter_route_targets(targets: str | Sequence[str]) -> tuple[str, ...]:
    """Normalize a single route target string or sequence of targets into a tuple."""
    if isinstance(targets, str):
        return (targets,)
    return tuple(targets)


def _collect_workflow_edges(workflow: DynamicWorkflow) -> list[Edge]:
    """Collect explicit workflow edges merged with ClassifierNode.routes without duplicates."""
    edges: list[Edge] = []
    seen: set[tuple[str, str, str | None]] = set()
    for edge in workflow.edges:
        key = (edge.source, edge.target, edge.route)
        if key not in seen:
            seen.add(key)
            edges.append(edge)
    for name, node in workflow.nodes.items():
        if isinstance(node, ClassifierNode) and node.routes is not None:
            for route_key, targets in node.routes.items():
                for target in _iter_route_targets(targets):
                    key = (name, target, route_key)
                    if key not in seen:
                        seen.add(key)
                        edges.append(Edge(source=name, target=target, route=route_key))
    return edges


def _validate_dependencies_recursive(workflow: DynamicWorkflow, visited_workflows: frozenset[int]) -> None:
    """Validate workflow dependencies, ClassifierNode routes, and nested sub-workflows recursively."""
    wf_id = id(workflow)
    if wf_id in visited_workflows:
        msg = f"Nested workflow cycle detected involving '{workflow.name}'"
        raise ValueError(msg)
    next_visited = visited_workflows | {wf_id}

    _validate_schema(workflow.input_schema, f"Workflow '{workflow.name}' input_schema")
    _validate_schema(workflow.output_schema, f"Workflow '{workflow.name}' output_schema")
    _validate_max_visits(workflow.max_visits, workflow.name, allow_none=False)

    all_nodes = set(workflow.nodes.keys())
    _validate_workflow_nodes(workflow, all_nodes, next_visited)

    effective_edges = _collect_workflow_edges(workflow)
    for edge in effective_edges:
        if edge.source not in all_nodes:
            msg = f"Edge source '{edge.source}' does not exist in workflow '{workflow.name}'"
            raise ValueError(msg)
        if edge.target not in all_nodes:
            msg = f"Edge target '{edge.target}' does not exist in workflow '{workflow.name}'"
            raise ValueError(msg)

    if not workflow.nodes:
        return

    _validate_workflow_cycles(workflow, all_nodes, effective_edges)


def _validate_workflow_nodes(
    workflow: DynamicWorkflow,
    all_nodes: set[str],
    next_visited: frozenset[int],
) -> None:
    """Validate per-node settings, ToolNode/ClassifierNode config, nested workflows, and dependencies."""
    for name, node in workflow.nodes.items():
        _validate_node_timeout(node.timeout_seconds, name)
        _validate_max_visits(node.max_visits, name)
        _validate_max_parallel_workers(node.max_parallel_workers, name)
        _validate_schema(node.output_schema, f"Node '{name}' output_schema")
        if isinstance(node, ToolNode) and node.tool is None:
            msg = f"ToolNode '{name}' requires a tool"
            raise ValueError(msg)
        if isinstance(node, ClassifierNode):
            _validate_classifier_node_config(name, node, workflow.name, all_nodes)
        if node.workflow is not None:
            _validate_dependencies_recursive(node.workflow, next_visited)
        for dep in node.depends_on:
            if dep not in all_nodes:
                msg = f"Node '{name}' depends on unknown node '{dep}'"
                raise ValueError(msg)


def _validate_classifier_node_config(
    name: str,
    node: ClassifierNode,
    workflow_name: str,
    all_nodes: set[str],
) -> None:
    """Validate ClassifierNode classifier presence and declared route targets."""
    if node.classifier is None:
        msg = f"ClassifierNode '{name}' requires a classifier"
        raise ValueError(msg)
    if node.routes is not None:
        for targets in node.routes.values():
            for target in _iter_route_targets(targets):
                if target not in all_nodes:
                    msg = (
                        f"ClassifierNode '{name}' route target '{target}' does not exist in workflow '{workflow_name}'"
                    )
                    raise ValueError(msg)


def _validate_workflow_cycles(
    workflow: DynamicWorkflow,
    all_nodes: set[str],
    effective_edges: Sequence[Edge],
) -> None:
    """Reject unconditional dependency cycles and graphs lacking any entry node."""
    all_edges: list[Edge] = [
        Edge(source=dep, target=name, route=None) for name, node in workflow.nodes.items() for dep in node.depends_on
    ]
    all_edges.extend(effective_edges)

    for scc in _tarjan_scc(workflow.nodes.keys(), all_edges):
        scc_set = set(scc)
        has_self_loop = len(scc) == 1 and any(e.source == scc[0] and e.target == scc[0] for e in all_edges)
        if len(scc) <= 1 and not has_self_loop:
            continue
        scc_edges = [e for e in all_edges if e.source in scc_set and e.target in scc_set]
        has_route = any(e.route is not None for e in scc_edges)
        has_condition = any(workflow.nodes[n].condition is not None for n in scc_set)
        if not has_route and not has_condition:
            msg = f"Workflow stalled: circular or unresolved dependencies in {scc_set}"
            raise RuntimeError(msg)

    unconditional_edges = [
        e
        for e in all_edges
        if e.route is None and workflow.nodes[e.source].condition is None and workflow.nodes[e.target].condition is None
    ]
    for scc in _tarjan_scc(workflow.nodes.keys(), unconditional_edges):
        has_self_loop = len(scc) == 1 and any(e.source == scc[0] and e.target == scc[0] for e in unconditional_edges)
        if len(scc) > 1 or has_self_loop:
            msg = f"Workflow stalled: circular or unresolved dependencies in {set(scc)}"
            raise RuntimeError(msg)

    has_entry = False
    for name, node in workflow.nodes.items():
        has_incoming = bool(node.depends_on) or any(e.target == name and e.source != name for e in effective_edges)
        if not has_incoming or node.loop_entry:
            has_entry = True
            break
    if not has_entry:
        msg = f"Workflow stalled: circular or unresolved dependencies in {all_nodes}"
        raise RuntimeError(msg)


@dataclass(slots=True)
class _GraphIndex:
    """Precomputed edge and entry-node index for event-driven workflow scheduling."""

    uncond_preds: dict[str, list[str]]
    uncond_targets: dict[str, list[str]]
    routed_out_edges: dict[str, list[Edge]]
    routed_in_edges: dict[str, list[Edge]]
    adjacency: dict[str, list[str]]
    entry_nodes: list[str]


def _build_graph_index(workflow: DynamicWorkflow) -> _GraphIndex:
    """Build edge and entry-node lookup tables for a DynamicWorkflow."""
    effective_edges = _collect_workflow_edges(workflow)
    routed_pairs = {(e.source, e.target) for e in effective_edges if e.route is not None}
    uncond_preds: dict[str, list[str]] = {name: [] for name in workflow.nodes}
    uncond_targets: dict[str, list[str]] = {name: [] for name in workflow.nodes}
    routed_out_edges: dict[str, list[Edge]] = defaultdict(list)
    routed_in_edges: dict[str, list[Edge]] = defaultdict(list)
    adjacency: dict[str, list[str]] = defaultdict(list)

    for name, node in workflow.nodes.items():
        seen_preds: set[str] = set()
        for dep in node.depends_on:
            if dep not in seen_preds and (dep, name) not in routed_pairs:
                seen_preds.add(dep)
                uncond_preds[name].append(dep)
                uncond_targets[dep].append(name)
            if name not in adjacency[dep]:
                adjacency[dep].append(name)

    for edge in effective_edges:
        if edge.target not in adjacency[edge.source]:
            adjacency[edge.source].append(edge.target)
        if edge.route is None:
            if edge.source not in uncond_preds[edge.target] and (edge.source, edge.target) not in routed_pairs:
                uncond_preds[edge.target].append(edge.source)
                uncond_targets[edge.source].append(edge.target)
        else:
            routed_out_edges[edge.source].append(edge)
            routed_in_edges[edge.target].append(edge)

    entry_nodes = [
        name
        for name, node in workflow.nodes.items()
        if (not node.depends_on and not any(e.target == name and e.source != name for e in effective_edges))
        or node.loop_entry
    ]
    return _GraphIndex(
        uncond_preds=uncond_preds,
        uncond_targets=uncond_targets,
        routed_out_edges=routed_out_edges,
        routed_in_edges=routed_in_edges,
        adjacency=adjacency,
        entry_nodes=entry_nodes,
    )


def _match_routed_edges(out_edges: Sequence[Edge], raw_out: Any) -> list[Edge]:
    """Select matching outgoing routed edges or fallback to DEFAULT_ROUTE edges."""
    if isinstance(raw_out, RouteDecision):
        selected_set = set(raw_out.routes)
        matched = [e for e in out_edges if e.route in selected_set]
        return matched or [e for e in out_edges if e.route == DEFAULT_ROUTE]
    if isinstance(raw_out, str):
        matched = [e for e in out_edges if e.route == raw_out]
        return matched or [e for e in out_edges if e.route == DEFAULT_ROUTE]
    return [e for e in out_edges if e.route == DEFAULT_ROUTE]


@dataclass(slots=True)
class _GraphScheduler:
    """Mutable scheduler state coordinating ready-queue activation and skip propagation."""

    workflow: DynamicWorkflow
    ctx: WorkflowContext
    index: _GraphIndex
    send_channel: "MemoryObjectSendStream[str]"
    emit: Callable[[WorkflowEvent], None] | None = None
    in_flight: set[str] = field(default_factory=set)
    settled_gen: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    consumed_gen: dict[str, dict[str, int]] = field(default_factory=lambda: defaultdict(dict))
    triggered_once: set[str] = field(default_factory=set)
    routed_activated: set[str] = field(default_factory=set)
    deferred_untaken: set[str] = field(default_factory=set)

    def enqueue(self, target: str) -> None:
        """Schedule a node for execution if not already queued or running."""
        if self.ctx.status == "paused":
            return
        if self.ctx.cancel_event is not None and self.ctx.cancel_event.is_set():
            return
        if target in self.in_flight:
            return
        self.in_flight.add(target)
        self.send_channel.send_nowait(target)

    def finish_node(self, node_name: str, *, settled: bool = True) -> None:
        """Release a worker, propagating only results that reached a terminal state."""
        self.in_flight.discard(node_name)
        if settled:
            result = self.ctx.step_results[node_name]
            if result.status != "skipped":
                self.settled_gen[node_name] += 1
            if self.ctx.status == "paused":
                self.ctx.queue_resume_propagation(node_name)
            elif self.ctx.cancel_event is None or not self.ctx.cancel_event.is_set():
                self.propagate(node_name)
                self.resolve_deferred_untaken()
        if not self.in_flight:
            self.send_channel.close()

    def mark_skipped_record(self, target: str) -> None:
        """Record a skipped step result and emit a node_skipped event."""
        self.ctx.step_results[target] = StepResult(node_name=target, output=None, status="skipped")
        self.ctx.node_outputs[target] = None
        self.ctx.state[target] = None
        self.settled_gen[target] += 1
        if self.emit is not None:
            self.emit(
                WorkflowEvent(
                    event_type="node_skipped",
                    run_id=self.ctx.run_id,
                    workflow_name=self.workflow.name,
                    node_name=target,
                )
            )

    def record_consumed(self, target: str) -> None:
        """Record consumed upstream generations for a scheduled node."""
        self.triggered_once.add(target)
        for pred in self.index.uncond_preds[target]:
            self.consumed_gen[target][pred] = self.settled_gen[pred]

    def _can_schedule_uncond(self, target: str, source: str) -> bool:
        target_node = self.workflow.nodes[target]
        preds = self.index.uncond_preds[target]
        if self.index.routed_in_edges[target] and target not in self.routed_activated and not target_node.loop_entry:
            return False
        if isinstance(target_node, JoinNode) and target_node.join_mode == "any":
            return self._can_schedule_join_any(target, source, preds)
        all_settled = all(p in self.ctx.step_results for p in preds)
        advanced = self.settled_gen[source] > self.consumed_gen[target].get(source, 0)
        return all_settled and advanced and target not in self.in_flight

    def _can_schedule_join_any(self, target: str, source: str, preds: Sequence[str]) -> bool:
        source_result = self.ctx.step_results.get(source)
        if source_result is not None and source_result.status == "completed":
            if target not in self.triggered_once:
                return True
            return (
                self.settled_gen[source] > 1
                and self.settled_gen[source] > self.consumed_gen[target].get(source, 0)
                and target not in self.in_flight
            )
        if target in self.triggered_once:
            return False
        all_settled = all(p in self.ctx.step_results for p in preds)
        none_completed = all(
            self.ctx.step_results[p].status != "completed" for p in preds if p in self.ctx.step_results
        )
        return all_settled and none_completed

    def propagate(self, source: str) -> None:
        """Propagate a settled result before checking which routed branches remain reachable."""
        result = self.ctx.step_results[source]
        if result.status != "completed":
            self._propagate_skipped(source)
            return
        raw_out = self.ctx.get_raw_output(source, result.output)
        for target in self.index.uncond_targets[source]:
            if self._can_schedule_uncond(target, source):
                self.record_consumed(target)
                self.enqueue(target)

        out_edges = self.index.routed_out_edges[source]
        if not out_edges:
            return
        matched = _match_routed_edges(out_edges, raw_out)
        seen_taken: set[str] = set()
        for edge in matched:
            if edge.target in seen_taken:
                continue
            seen_taken.add(edge.target)
            self.routed_activated.add(edge.target)
            self.ctx.record_routed_target(edge.target)
            self.deferred_untaken.discard(edge.target)
            preds = self.index.uncond_preds[edge.target]
            if not preds or all(p in self.ctx.step_results for p in preds):
                self.record_consumed(edge.target)
                self.enqueue(edge.target)

        for edge in out_edges:
            if edge.target not in seen_taken:
                self.deferred_untaken.add(edge.target)

    def _propagate_skipped(self, source: str) -> None:
        for target in self.index.uncond_targets[source]:
            if not self._can_schedule_uncond(target, source):
                continue
            self.record_consumed(target)
            target_node = self.workflow.nodes[target]
            if _should_skip_predecessors(target_node, self.ctx, self.index.uncond_preds[target]):
                self.mark_skipped_record(target)
                self.propagate(target)
            else:
                self.enqueue(target)
        for edge in self.index.routed_out_edges[source]:
            self.deferred_untaken.add(edge.target)

    def resolve_deferred_untaken(self) -> None:
        """Mark untaken routed targets as skipped once no longer reachable from active nodes."""
        while self.deferred_untaken:
            reachable = _compute_reachable(self.in_flight, self.index.adjacency)
            progressed = False
            for candidate in list(self.deferred_untaken):
                if (
                    candidate in self.ctx.step_results
                    or candidate in self.in_flight
                    or candidate in self.routed_activated
                ):
                    self.deferred_untaken.discard(candidate)
                    continue
                if candidate not in reachable:
                    self.deferred_untaken.discard(candidate)
                    self.mark_skipped_record(candidate)
                    progressed = True
                    self.propagate(candidate)
                    break
            if not progressed:
                break


def _validate_initial_state(workflow: DynamicWorkflow, raw_state: dict[str, Any]) -> None:
    """Validate initial workflow state against workflow.input_schema when configured."""
    if workflow.input_schema is None:
        return
    try:
        msgspec.convert(raw_state, workflow.input_schema)
    except msgspec.ValidationError as exc:
        msg = f"Workflow '{workflow.name}' initial_state failed input_schema validation: {exc}"
        raise ValueError(msg) from exc


def _validate_node_output(node: WorkflowNode, unwrapped_out: Any) -> None:
    """Validate a completed node's unwrapped output against node.output_schema when configured."""
    if node.output_schema is None:
        return
    try:
        msgspec.convert(unwrapped_out, node.output_schema)
    except msgspec.ValidationError as exc:
        msg = f"Node '{node.name}' output failed output_schema validation: {exc}"
        raise ValueError(msg) from exc


def _validate_workflow_output(workflow: DynamicWorkflow, ctx: WorkflowContext) -> None:
    """Validate final workflow state against workflow.output_schema when completed."""
    if workflow.output_schema is None or ctx.status != "completed":
        return
    try:
        msgspec.convert(dict(ctx.state), workflow.output_schema)
    except msgspec.ValidationError as exc:
        ctx.status = "failed"
        msg = f"Workflow '{workflow.name}' final state failed output_schema validation: {exc}"
        raise ValueError(msg) from exc


def _tolerates_failure(workflow: DynamicWorkflow, index: _GraphIndex, node_name: str) -> bool:
    """Continue only if every consumer explicitly allows a failed input."""
    targets = index.uncond_targets[node_name]
    if not targets or index.routed_out_edges[node_name]:
        return False
    for target in targets:
        node = workflow.nodes[target]
        if not isinstance(node, JoinNode) or not node.allow_failed:
            return False
    return True


def _should_skip_predecessors(node: WorkflowNode, ctx: WorkflowContext, preds: Sequence[str]) -> bool:
    """Check predecessor status without evaluating the worker's condition."""
    recorded = [ctx.step_results[p] for p in preds if p in ctx.step_results]
    if not recorded:
        return False
    if any(r.status == "failed" for r in recorded) and not (isinstance(node, JoinNode) and node.allow_failed):
        return True
    if any(r.status == "completed" for r in recorded):
        return False
    return not (isinstance(node, JoinNode) and node.join_mode == "any" and len(recorded) < len(preds))


def _compute_reachable(roots: set[str], adjacency: Mapping[str, list[str]]) -> set[str]:
    """Return all node names reachable from any root node along directed graph edges."""
    visited: set[str] = set()
    stack = list(roots)
    while stack:
        curr = stack.pop()
        if curr in visited:
            continue
        visited.add(curr)
        stack.extend(nxt for nxt in adjacency.get(curr, ()) if nxt not in visited)
    return visited


def _tarjan_scc(nodes: Sequence[str] | Any, edges: Sequence[Edge]) -> list[list[str]]:
    """Compute strongly connected components using Tarjan's algorithm."""
    adj: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        adj[edge.source].append(edge.target)

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def _strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in adj[node]:
            if nxt not in indices:
                _strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            sccs.append(component)

    for node in nodes:
        if node not in indices:
            _strongconnect(node)

    return sccs


def _unwrap_single_exception(exc: BaseException) -> BaseException:
    """Unwrap single-item ExceptionGroup wrappers raised by AnyIO task groups."""
    current = exc
    while True:
        sub = getattr(current, "exceptions", None)
        if isinstance(sub, (list, tuple)) and len(sub) == 1 and isinstance(sub[0], BaseException):
            current = sub[0]
        else:
            return current


def _validate_node_timeout(timeout_seconds: float | None, name: str) -> None:
    """Validate that an optional workflow node timeout is finite and strictly positive."""
    if timeout_seconds is None:
        return
    if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        msg = f"Node '{name}' timeout_seconds must be positive and finite"
        raise ValueError(msg)


def _validate_max_visits(max_visits: int | None, name: str, *, allow_none: bool = True) -> None:
    """Validate that an optional workflow or node visit cap is a positive integer."""
    if max_visits is None:
        if allow_none:
            return
        msg = f"'{name}' max_visits must be a positive integer"
        raise ValueError(msg)
    if isinstance(max_visits, bool) or not isinstance(max_visits, int) or max_visits <= 0:
        msg = f"'{name}' max_visits must be a positive integer"
        raise ValueError(msg)


def _validate_max_parallel_workers(max_parallel_workers: int | None, name: str) -> None:
    """Validate that an optional parallel_worker concurrency limit is a positive integer."""
    if max_parallel_workers is None:
        return
    if isinstance(max_parallel_workers, bool) or not isinstance(max_parallel_workers, int) or max_parallel_workers <= 0:
        msg = f"Node '{name}' max_parallel_workers must be a positive integer"
        raise ValueError(msg)


def _validate_schema(schema: type[Any] | None, label: str) -> None:
    """Validate that an optional schema annotation is supported by msgspec."""
    if schema is None:
        return
    try:
        msgspec.inspect.type_info(schema)
    except TypeError as exc:
        msg = f"{label} must be a valid msgspec schema type: {exc}"
        raise ValueError(msg) from exc


def _set_workflow_status(ctx: WorkflowContext, status: WorkflowStatus) -> None:
    """Assign lifecycle status on WorkflowContext without narrowing caller type inference."""
    ctx.status = status


def _advance_node_visit(
    workflow: DynamicWorkflow,
    ctx: WorkflowContext,
    node_name: str,
    *,
    node: WorkflowNode | None = None,
) -> None:
    """Increment node visit count and raise RuntimeError when exceeding max_visits."""
    resolved_node = node if node is not None else workflow.nodes[node_name]
    effective_max_visits = resolved_node.max_visits if resolved_node.max_visits is not None else workflow.max_visits
    next_visit = ctx.visit_counts.get(node_name, 0) + 1
    if next_visit > effective_max_visits:
        msg = f"Node '{node_name}' exceeded max_visits ({effective_max_visits})"
        raise RuntimeError(msg)
    ctx.visit_counts[node_name] = next_visit


def _emit_workflow_event(
    event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    event: WorkflowEvent,
) -> None:
    """Emit a WorkflowEvent without blocking when streaming is active."""
    if event_send is None:
        return
    with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
        event_send.send_nowait(event)


def _emit_terminal_workflow_event(
    event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    workflow: DynamicWorkflow,
    ctx: WorkflowContext,
    event_type: Literal["workflow_paused", "workflow_cancelled", "workflow_completed"],
) -> None:
    """Emit a terminal workflow lifecycle event with attached WorkflowContext."""
    _emit_workflow_event(
        event_send,
        WorkflowEvent(
            event_type=event_type,
            run_id=ctx.run_id,
            workflow_name=workflow.name,
            status=ctx.status,
            context=ctx,
        ),
    )


def _record_node_completion(
    ctx: WorkflowContext,
    workflow: DynamicWorkflow,
    node_name: str,
    raw_out: Any,
    unwrapped_out: Any,
    attempt: int,
    event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
) -> None:
    """Record node completion outputs on WorkflowContext and emit node_completed."""
    ctx.step_results[node_name] = StepResult(
        node_name=node_name,
        output=unwrapped_out,
        status="completed",
    )
    ctx.node_outputs[node_name] = unwrapped_out
    ctx.state[node_name] = unwrapped_out
    ctx.record_raw_output(node_name, raw_out)
    _emit_workflow_event(
        event_send,
        WorkflowEvent(
            event_type="node_completed",
            run_id=ctx.run_id,
            workflow_name=workflow.name,
            node_name=node_name,
            attempt=attempt,
            output=unwrapped_out,
        ),
    )


def _record_node_pause(
    ctx: WorkflowContext,
    workflow: DynamicWorkflow,
    node_name: str,
    exc: RequestInput,
    attempt: int,
    event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
) -> None:
    """Stamp interrupt metadata, pause WorkflowContext, and emit input_requested."""
    if exc.node_name is None:
        exc.node_name = node_name
    if exc.rerun_on_resume:
        ctx.visit_counts[node_name] = max(0, ctx.visit_counts.get(node_name, 1) - 1)
    ctx.step_results[node_name] = StepResult(node_name=node_name, output=None, status="paused")
    ctx.pending_interrupts.append(exc)
    ctx.status = "paused"
    _emit_workflow_event(
        event_send,
        WorkflowEvent(
            event_type="input_requested",
            run_id=ctx.run_id,
            workflow_name=workflow.name,
            node_name=node_name,
            attempt=attempt,
            interrupt=exc,
        ),
    )


def _record_node_failure(
    ctx: WorkflowContext,
    workflow: DynamicWorkflow,
    node_name: str,
    exc: Exception,
    attempt: int,
    event_send: "MemoryObjectSendStream[WorkflowEvent] | None",
    *,
    tolerated: bool = False,
) -> None:
    """Record terminal node failure state on WorkflowContext and emit node_failed."""
    error_text = f"{type(exc).__name__}: {exc}"
    ctx.step_results[node_name] = StepResult(
        node_name=node_name,
        output=None,
        status="failed",
        error=error_text,
    )
    if tolerated:
        ctx.node_outputs.pop(node_name, None)
        ctx.state.pop(node_name, None)
    else:
        ctx.status = "failed"
    _emit_workflow_event(
        event_send,
        WorkflowEvent(
            event_type="node_failed",
            run_id=ctx.run_id,
            workflow_name=workflow.name,
            node_name=node_name,
            attempt=attempt,
            error=error_text,
        ),
    )


def _record_node_cancelled(ctx: WorkflowContext, node_name: str) -> None:
    """Record cooperative cancellation status for a node and workflow context."""
    ctx.step_results[node_name] = StepResult(node_name=node_name, output=None, status="cancelled")
    ctx.status = "cancelled"


async def _sleep_or_cancel(delay: float, cancel_event: anyio.Event | None) -> bool:
    """Sleep for retry backoff delay or wake early when cancel_event is set."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    if delay <= 0.0:
        return False
    if cancel_event is None:
        await anyio.sleep(delay)
        return False

    async with anyio.create_task_group() as tg:

        async def _wait_delay() -> None:
            await anyio.sleep(delay)
            tg.cancel_scope.cancel()

        async def _wait_cancel() -> None:
            await cancel_event.wait()
            tg.cancel_scope.cancel()

        tg.start_soon(_wait_delay)
        tg.start_soon(_wait_cancel)

    return cancel_event.is_set()


def _apply_resume_inputs(
    workflow: DynamicWorkflow,
    ctx: WorkflowContext,
    inputs: dict[str, Any] | None,
) -> None:
    """Resolve supplied resume inputs against pending interrupts and update WorkflowContext."""
    supplied = dict(inputs or {})
    node_name_counts = Counter(intr.node_name for intr in ctx.pending_interrupts if intr.node_name is not None)
    remaining: list[RequestInput] = []

    for intr in ctx.pending_interrupts:
        if intr.interrupt_id in supplied:
            raw_val = supplied[intr.interrupt_id]
        elif intr.node_name is not None and intr.node_name in supplied:
            if node_name_counts[intr.node_name] > 1:
                msg = (
                    f"Ambiguous resume input for node '{intr.node_name}': "
                    "multiple pending interrupts share this node_name; provide interrupt_id"
                )
                raise ValueError(msg)
            raw_val = supplied[intr.node_name]
        else:
            remaining.append(intr)
            continue

        if intr.response_schema is not None:
            try:
                validated_val = msgspec.convert(raw_val, intr.response_schema)
            except msgspec.ValidationError as exc:
                target_label = intr.node_name or intr.interrupt_id
                msg = f"Resume input for '{target_label}' failed response_schema validation: {exc}"
                raise ValueError(msg) from exc
        else:
            validated_val = raw_val

        ctx.resume_inputs[intr.interrupt_id] = validated_val
        if intr.node_name is not None and node_name_counts[intr.node_name] == 1:
            ctx.resume_inputs[intr.node_name] = validated_val

        if intr.node_name is not None:
            if intr.rerun_on_resume:
                ctx.step_results.pop(intr.node_name, None)
            else:
                unwrapped = validated_val.output if isinstance(validated_val, RouteDecision) else validated_val
                if intr.node_name in workflow.nodes:
                    _validate_node_output(workflow.nodes[intr.node_name], unwrapped)
                ctx.step_results[intr.node_name] = StepResult(
                    node_name=intr.node_name,
                    output=unwrapped,
                    status="completed",
                )
                ctx.node_outputs[intr.node_name] = unwrapped
                ctx.state[intr.node_name] = unwrapped
                ctx.record_raw_output(intr.node_name, validated_val)
                ctx.queue_resume_propagation(intr.node_name)

    ctx.pending_interrupts = remaining


def _seed_resumed_scheduler(
    workflow: DynamicWorkflow,
    ctx: WorkflowContext,
    index: _GraphIndex,
    scheduler: _GraphScheduler,
) -> None:
    """Restore scheduler generations and enqueue ready nodes when resuming a paused run."""
    scheduler.routed_activated.update(ctx.routed_targets())

    pending_propagations = ctx.consume_resume_propagations()
    pending_set = set(pending_propagations)

    for node_name, result in ctx.step_results.items():
        if result.status in ("completed", "skipped", "failed"):
            if node_name in pending_set:
                prior_gen = ctx.visit_counts.get(node_name, 0) - 1
                if prior_gen > 0:
                    scheduler.settled_gen[node_name] = prior_gen
            else:
                scheduler.settled_gen[node_name] = max(ctx.visit_counts.get(node_name, 0), 1)
    for node_name, result in ctx.step_results.items():
        if result.status in ("completed", "skipped", "failed"):
            scheduler.record_consumed(node_name)

    for pending_name in pending_propagations:
        if pending_name in workflow.nodes:
            scheduler.settled_gen[pending_name] = max(ctx.visit_counts.get(pending_name, 0), 1)
            scheduler.propagate(pending_name)

    for node_name, node in workflow.nodes.items():
        if node_name in ctx.step_results or node_name in scheduler.in_flight:
            continue
        is_entry = node_name in index.entry_nodes
        has_routed_in = bool(index.routed_in_edges[node_name])
        routed_ready = not has_routed_in or node_name in scheduler.routed_activated or node.loop_entry
        preds = index.uncond_preds[node_name]
        preds_settled = all(
            p in ctx.step_results and ctx.step_results[p].status in ("completed", "skipped", "failed") for p in preds
        )
        if is_entry or (routed_ready and preds_settled and (bool(preds) or node_name in scheduler.routed_activated)):
            if preds and _should_skip_predecessors(node, ctx, preds):
                scheduler.mark_skipped_record(node_name)
                scheduler.propagate(node_name)
            else:
                scheduler.record_consumed(node_name)
                scheduler.enqueue(node_name)

    scheduler.resolve_deferred_untaken()
    if not scheduler.in_flight:
        scheduler.send_channel.close()


__all__ = (
    "DEFAULT_ROUTE",
    "ClassifierNode",
    "DynamicWorkflow",
    "Edge",
    "JoinNode",
    "RequestInput",
    "RetryConfig",
    "RouteDecision",
    "StepResult",
    "StepStatus",
    "ToolNode",
    "WorkflowContext",
    "WorkflowEngine",
    "WorkflowEvent",
    "WorkflowNode",
    "WorkflowStatus",
    "run_workflow_node",
    "should_skip",
)

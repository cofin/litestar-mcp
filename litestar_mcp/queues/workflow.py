"""Durable workflow execution engine and tasks for litestar-queues."""

import logging
import math
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio
import msgspec
from litestar.exceptions import ImproperlyConfiguredException, SerializationException
from litestar.plugins import InitPlugin
from litestar_queues import QueuePlugin, task

from litestar_mcp._compat import register_provider
from litestar_mcp.agent.spec import Agent
from litestar_mcp.agent.workflow import (
    DynamicWorkflow,
    JoinNode,
    RequestInput,
    RouteDecision,
    WorkflowContext,
    WorkflowEngine,
    WorkflowNode,
    _build_graph_index,
    _compute_reachable,
    _iter_route_targets,
    _match_routed_edges,
    _tolerates_failure,
    _validate_node_output,
    run_workflow_node,
    should_skip,
)
from litestar_mcp.queues.dependencies import TaskDependencyChain
from litestar_mcp.queues.workflow_store import (
    NodeRecord,
    RunStatus,
    WorkflowInterrupt,
    WorkflowRun,
    WorkflowStore,
)
from litestar_mcp.utils import resolve_app_store

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.config.app import AppConfig
    from litestar.stores.base import Store
    from litestar_queues import QueueService

    from litestar_mcp.agent.runtime import AgentRuntime
    from litestar_mcp.agent.workflow import _GraphIndex

__all__ = (
    "ADVANCE_TASK",
    "EXECUTE_NODE_TASK",
    "WATCHDOG_TASK",
    "DurableWorkflowEngine",
    "WorkflowRegistry",
    "advance_workflow",
    "execute_workflow_node",
    "watch_workflow",
)

logger = logging.getLogger(__name__)

ADVANCE_TASK = "litestar_mcp.workflow.advance"
EXECUTE_NODE_TASK = "litestar_mcp.workflow.execute_node"
WATCHDOG_TASK = "litestar_mcp.workflow.watchdog"
WORKFLOW_TASKS = frozenset({ADVANCE_TASK, EXECUTE_NODE_TASK, WATCHDOG_TASK})
WORKFLOW_STORE_NAME = "litestar_mcp_workflows"


def _node_task_key(run_id: str, node: str, attempt: int) -> str:
    """Return the task reservation key for a workflow node attempt."""
    if attempt <= 1:
        return f"wf-node:{run_id}:{node}"
    return f"wf-node:{run_id}:{node}:a{attempt}"


async def _reset_node_attempt_identities(
    service: "QueueService",
    run_id: str,
    node_name: str,
    node_def: WorkflowNode | None,
    existing: NodeRecord | None,
) -> None:
    """Reset attempt-scoped task reservations for one workflow node."""
    configured_max = node_def.retry.max_attempts if node_def is not None and node_def.retry is not None else 1
    observed_attempt = existing.attempt if existing is not None else 1
    total_attempts = max(1, configured_max, observed_attempt)
    for attempt_num in range(1, total_attempts + 1):
        await service.reset_task_identity(_node_task_key(run_id, node_name, attempt_num))


def _resolve_routed_output(record: NodeRecord) -> Any:
    """Extract a RouteDecision or raw output from a persisted NodeRecord."""
    if record.routes is not None:
        unwrapped = (
            record.output["output"]
            if isinstance(record.output, dict) and "routes" in record.output and "output" in record.output
            else record.output
        )
        return RouteDecision(routes=record.routes, output=unwrapped)
    if isinstance(record.output, RouteDecision):
        return record.output
    if isinstance(record.output, dict) and "routes" in record.output and "output" in record.output:
        raw_routes = record.output["routes"]
        if isinstance(raw_routes, str):
            routes_tuple: tuple[str, ...] = (raw_routes,)
        elif isinstance(raw_routes, (list, tuple)):
            routes_tuple = tuple(str(item) for item in raw_routes)
        else:
            return record.output
        return RouteDecision(routes=routes_tuple, output=record.output["output"])
    return record.output


SETTLED_NODE_STATUSES = frozenset(("completed", "skipped", "failed", "cancelled"))


def _collect_routing_state(
    nodes: Mapping[str, NodeRecord],
    index: "_GraphIndex",
) -> tuple[set[str], set[str]]:
    """Compute routed-activated and deferred-untaken node sets from settled node records."""
    routed_activated: set[str] = set()
    deferred_untaken: set[str] = set()
    for src_name, record in nodes.items():
        out_edges = index.routed_out_edges[src_name]
        if not out_edges:
            continue
        if record.status == "completed":
            raw_out = _resolve_routed_output(record)
            matched = _match_routed_edges(out_edges, raw_out)
            taken = {edge.target for edge in matched}
            routed_activated.update(taken)
            for edge in out_edges:
                if edge.target not in taken:
                    deferred_untaken.add(edge.target)
        elif record.status in ("skipped", "failed", "cancelled"):
            for edge in out_edges:
                deferred_untaken.add(edge.target)
    deferred_untaken -= routed_activated
    deferred_untaken -= set(nodes.keys())
    return routed_activated, deferred_untaken


def _collect_ready_nodes(
    workflow: DynamicWorkflow,
    nodes: Mapping[str, NodeRecord],
    index: "_GraphIndex",
    routed_activated: set[str],
) -> list[str]:
    """Identify unscheduled workflow nodes whose routing and upstream dependencies are satisfied."""
    ready_nodes: list[str] = []
    for name, node in workflow.nodes.items():
        if name in nodes:
            continue
        if index.routed_in_edges[name] and name not in routed_activated and not node.loop_entry:
            continue
        preds = index.uncond_preds[name]
        if isinstance(node, JoinNode) and node.join_mode == "any":
            any_completed = any(p in nodes and nodes[p].status == "completed" for p in preds)
            all_preds_settled = all(p in nodes and nodes[p].status in SETTLED_NODE_STATUSES for p in preds)
            if not (any_completed or all_preds_settled):
                continue
        elif not all(p in nodes and nodes[p].status in SETTLED_NODE_STATUSES for p in preds):
            continue
        ready_nodes.append(name)
    return ready_nodes


class WorkflowRegistry:
    """Maps workflow names to DynamicWorkflow definitions available in every worker."""

    def __init__(self, workflows: Iterable[DynamicWorkflow] = ()) -> None:
        """Initialize registry and validate that all workflows are valid DAGs.

        Args:
            workflows: Iterable of DynamicWorkflow instances.

        Raises:
            ImproperlyConfiguredException: If a duplicate workflow name is encountered.
        """
        self._workflows: dict[str, DynamicWorkflow] = {}
        self._response_schemas: dict[str, dict[str, type[Any]]] = {}
        for wf in workflows:
            WorkflowEngine.validate_dependencies(wf)
            if wf.name in self._workflows:
                msg = f"Duplicate workflow name registered: {wf.name!r}"
                raise ImproperlyConfiguredException(msg)
            self._workflows[wf.name] = wf

    def register(
        self,
        workflow: DynamicWorkflow,
        *,
        response_schemas: Mapping[str, type[Any]] | None = None,
    ) -> None:
        """Register or update a workflow definition and optional named response schemas.

        Args:
            workflow: DynamicWorkflow definition to register.
            response_schemas: Optional mapping of schema names to msgspec types for
                cross-process `resume()` validation.
        """
        WorkflowEngine.validate_dependencies(workflow)
        self._workflows[workflow.name] = workflow
        if response_schemas is not None:
            schema_map = self._response_schemas.setdefault(workflow.name, {})
            for key, schema in response_schemas.items():
                schema_map[key] = schema
                schema_map[f"{schema.__module__}.{schema.__qualname__}"] = schema

    def get(self, name: str) -> DynamicWorkflow:
        """Retrieve a registered DynamicWorkflow by name.

        Args:
            name: Workflow identifier.

        Returns:
            The registered DynamicWorkflow.

        Raises:
            KeyError: If the workflow is not registered.
        """
        if name not in self._workflows:
            msg = f"Unknown workflow: {name!r}"
            raise KeyError(msg)
        return self._workflows[name]

    def get_response_schemas(self, name: str) -> Mapping[str, type[Any]]:
        """Retrieve registered response schemas for a workflow name.

        Args:
            name: Workflow identifier.

        Returns:
            Mapping of registered response schema names to schema types.
        """
        return self._response_schemas.get(name, {})


class DurableWorkflowEngine(InitPlugin):
    """Runs DynamicWorkflow definitions on litestar-queues with Store-backed state.

    Register the engine as a Litestar plugin next to ``QueuePlugin``. On app
    init it attaches its task dependencies to the queue configuration, resolves
    its store from the application's store registry, and exposes itself to
    route handlers as the ``workflow_engine`` dependency.
    """

    def __init__(
        self,
        workflows: Iterable[DynamicWorkflow] = (),
        *,
        store: "Store | None" = None,
        runtime_factory: Callable[[Agent], "AgentRuntime"] | None = None,
        queue: str = "workflow",
        watchdog_interval: float | None = 30.0,
        run_timeout_seconds: float = 86_400.0,
        store_ttl_seconds: int | None = None,
    ) -> None:
        """Initialize DurableWorkflowEngine.

        Args:
            workflows: DynamicWorkflow definitions available to every worker.
            store: Optional Litestar ``Store`` for run and node records. Defaults to
                the application's ``stores`` registry entry named
                ``litestar_mcp_workflows``, so a shared registry (for example Redis)
                configured on ``Litestar(stores=...)`` applies automatically.
            runtime_factory: Optional callable mapping Agent to AgentRuntime.
            queue: Target queue name for workflow tasks.
            watchdog_interval: Optional delay in seconds between watchdog checks.
                Must be positive and finite when provided.
            run_timeout_seconds: Maximum total duration before timing out a run.
                Must be positive and finite.
            store_ttl_seconds: Optional explicit TTL in seconds for stored run and
                node records. Defaults to at least 86,400 seconds and covers
                ``run_timeout_seconds`` plus watchdog headroom.
        """
        if isinstance(run_timeout_seconds, bool) or not math.isfinite(run_timeout_seconds) or run_timeout_seconds <= 0:
            msg = "run_timeout_seconds must be positive and finite"
            raise ValueError(msg)
        if watchdog_interval is not None and (
            isinstance(watchdog_interval, bool) or not math.isfinite(watchdog_interval) or watchdog_interval <= 0
        ):
            msg = "watchdog_interval must be positive and finite"
            raise ValueError(msg)
        if store_ttl_seconds is not None:
            if isinstance(store_ttl_seconds, bool) or not isinstance(store_ttl_seconds, int) or store_ttl_seconds <= 0:
                msg = "store_ttl_seconds must be a positive integer"
                raise ValueError(msg)
            resolved_ttl = store_ttl_seconds
        else:
            resolved_ttl = max(
                86_400,
                math.ceil(run_timeout_seconds) + max(3600, math.ceil((watchdog_interval or 0) * 4)),
            )

        self.registry = WorkflowRegistry(workflows)
        self.store_ttl_seconds = resolved_ttl
        self._store: WorkflowStore | None = (
            WorkflowStore(store, ttl_seconds=resolved_ttl) if store is not None else None
        )
        self.runtime_factory = runtime_factory
        self._queue = queue
        self.watchdog_interval = watchdog_interval
        self.run_timeout_seconds = run_timeout_seconds
        self._queue_plugin: QueuePlugin | None = None
        self._app: Litestar | None = None
        self._interrupt_schemas: dict[tuple[str, str], type[Any]] = {}

    def register(
        self,
        workflow: DynamicWorkflow,
        *,
        response_schemas: Mapping[str, type[Any]] | None = None,
    ) -> None:
        """Register a workflow definition and optional named response schemas for resume validation.

        Args:
            workflow: DynamicWorkflow definition to register.
            response_schemas: Optional mapping of schema names to msgspec types for
                cross-process `resume()` input validation.
        """
        self.registry.register(workflow, response_schemas=response_schemas)

    @property
    def store(self) -> WorkflowStore:
        """Durable run and node records."""
        if self._store is None:
            msg = "DurableWorkflowEngine has no store; register it in Litestar(plugins=[...]) or pass store="
            raise ImproperlyConfiguredException(msg)
        return self._store

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Wire task dependencies, the default store, the ``workflow_engine`` dependency, and app capture.

        Returns:
            The updated application configuration.
        """
        self._queue_plugin = TaskDependencyChain.attach(
            app_config,
            self.resolve_task_dependencies,
            owner="DurableWorkflowEngine",
        )
        if self._store is None:
            self._store = WorkflowStore(
                resolve_app_store(app_config, WORKFLOW_STORE_NAME),
                ttl_seconds=self.store_ttl_seconds,
            )
        register_provider(
            app_config,
            name="workflow_engine",
            factory=self._provide_engine,
            dep_type=DurableWorkflowEngine,
            sync_to_thread=False,
        )
        app_config.lifespan.append(self._lifespan)
        app_config.signature_namespace.setdefault("DurableWorkflowEngine", DurableWorkflowEngine)
        return app_config

    @asynccontextmanager
    async def _lifespan(self, app: "Litestar") -> AsyncIterator[None]:
        """Bind the running application for workflow queue service resolution and release it on shutdown."""
        self._capture_app(app)
        try:
            yield
        finally:
            self._app = None

    async def resolve_task_dependencies(
        self,
        task: Any,
        record: Any = None,
        task_context: Any = None,
    ) -> Mapping[str, object]:
        """Inject this engine into the workflow tasks.

        Returns:
            ``{"workflow_engine": self}`` for workflow tasks, otherwise an empty mapping.
        """
        if getattr(task, "name", None) in WORKFLOW_TASKS:
            return {"workflow_engine": self}
        return {}

    async def start(self, workflow: str, initial_state: dict[str, Any] | None = None) -> str:
        """Start a new durable workflow run and enqueue initial advance task.

        Args:
            workflow: Registered workflow name.
            initial_state: Optional initial state dictionary.

        Returns:
            The generated run_id string.

        Raises:
            ImproperlyConfiguredException: If immediate execution backend is used with watchdog.
        """
        definition = self.registry.get(workflow)
        service = self._queue_service()
        execution_backend = getattr(service.config, "execution_backend", None)
        if execution_backend == "immediate" and self.watchdog_interval is not None:
            msg = (
                "DurableWorkflowEngine watchdog requires a non-immediate execution backend (e.g. local, redis, sqlspec)"
            )
            raise ImproperlyConfiguredException(msg)

        run_id = uuid4().hex
        run = WorkflowRun(
            run_id=run_id,
            workflow=workflow,
            node_names=tuple(definition.nodes),
            state=dict(initial_state or {}),
        )
        await self.store.create_run(run)
        await service.enqueue(advance_workflow, run_id=run_id, queue=self._queue)
        if self.watchdog_interval is not None:
            await service.enqueue(
                watch_workflow,
                run_id=run_id,
                tick=1,
                key=f"wf-watchdog:{run_id}:1",
                run_after=self.watchdog_interval,
                queue=self._queue,
            )
        return run_id

    async def snapshot(self, run_id: str) -> tuple[WorkflowRun, WorkflowContext]:
        """Load the durable run record and reconstructed WorkflowContext.

        Args:
            run_id: Unique workflow run identifier.

        Returns:
            Tuple of (WorkflowRun, WorkflowContext).

        Raises:
            KeyError: If the workflow run does not exist.
        """
        run, nodes = await self._load_run(run_id)
        if run is None:
            msg = f"Unknown workflow run: {run_id!r}"
            raise KeyError(msg)
        return run, self.store.to_context(run, nodes)

    async def _load_run(self, run_id: str) -> tuple[WorkflowRun | None, dict[str, NodeRecord]]:
        """Read each node once for both pause detection and context reconstruction."""
        run = await self.store.get_run_record(run_id)
        if run is None:
            return None, {}
        nodes = await self.store.get_nodes(run_id, run.node_names or self.registry.get(run.workflow).nodes)
        self.store.restore_interrupts(run, nodes)
        return run, nodes

    async def advance(self, run_id: str) -> RunStatus | None:
        """Advance a durable workflow run by scheduling ready nodes or finalizing terminal state.

        Args:
            run_id: Unique workflow run identifier.

        Returns:
            The updated RunStatus, or None if run does not exist.
        """
        run, nodes = await self._load_run(run_id)
        if run is None or run.status != "running":
            return run.status if run is not None else None
        wf = self.registry.get(run.workflow)
        service = self._queue_service()
        ready_nodes = await self._resolve_ready_and_untaken(run_id, wf, nodes)

        for record in nodes.values():
            if record.status == "retrying":
                await self._enqueue_retry(service, run_id, record)
        for name in ready_nodes:
            await service.enqueue(
                execute_workflow_node,
                run_id=run_id,
                node=name,
                attempt=1,
                key=_node_task_key(run_id, name, 1),
                queue=self._queue,
            )

        all_settled = len(nodes) == len(wf.nodes) and all(r.status in SETTLED_NODE_STATUSES for r in nodes.values())
        if all_settled:
            return await self._finalize_settled_run(service, run_id, wf, nodes)
        return run.status

    async def _resolve_ready_and_untaken(
        self,
        run_id: str,
        workflow: DynamicWorkflow,
        nodes: dict[str, NodeRecord],
    ) -> list[str]:
        """Mark unreachable untaken routed branches as skipped and return ready node names."""
        index = _build_graph_index(workflow)
        while True:
            routed_activated, deferred_untaken = _collect_routing_state(nodes, index)
            ready_nodes = _collect_ready_nodes(workflow, nodes, index, routed_activated)
            active_roots = {n for n, r in nodes.items() if r.status == "retrying"} | set(ready_nodes)
            reachable = _compute_reachable(active_roots, index.adjacency)
            newly_skipped = False
            for candidate in sorted(deferred_untaken):
                if candidate not in reachable:
                    skip_rec = NodeRecord(node=candidate, status="skipped")
                    await self.store.put_node(run_id, skip_rec)
                    nodes[candidate] = skip_rec
                    newly_skipped = True
            if not newly_skipped:
                return ready_nodes

    async def _finalize_settled_run(
        self,
        service: "QueueService",
        run_id: str,
        workflow: DynamicWorkflow,
        nodes: Mapping[str, NodeRecord],
    ) -> RunStatus:
        """Finalize run status and release task reservations once all nodes are settled."""
        index = _build_graph_index(workflow)
        failures = [
            r for r in nodes.values() if r.status == "failed" and not _tolerates_failure(workflow, index, r.node)
        ]
        status: RunStatus = "failed" if failures else "completed"
        error = next((r.error for r in failures if r.error), None)
        updated_run = await self.store.set_run_status(run_id, status, error=error)
        await self._reset_node_identities(service, run_id, workflow, nodes)
        return updated_run.status

    async def execute_node(self, run_id: str, node: str, attempt: int = 1) -> None:
        """Execute a single workflow node, record its outcome, and schedule retry or advance.

        Args:
            run_id: Unique workflow run identifier.
            node: Target node name to execute.
            attempt: 1-based execution attempt number.
        """
        run, nodes = await self._load_run(run_id)
        if run is None or run.status in ("completed", "failed", "cancelled"):
            return
        existing = nodes.get(node)
        if existing is not None and (existing.status != "retrying" or attempt < existing.attempt):
            return
        if run.status == "paused":
            service = self._queue_service()
            await service.reset_task_identity(_node_task_key(run_id, node, attempt))
            latest = await self.store.get_run(run_id)
            if latest is not None and latest.status == "running":
                await service.enqueue(advance_workflow, run_id=run_id, queue=self._queue)
            return

        wf = self.registry.get(run.workflow)
        node_def = wf.nodes[node]
        index = _build_graph_index(wf)
        ctx = self.store.to_context(run, nodes)

        if should_skip(node_def, ctx, predecessors=index.uncond_preds[node]):
            await self.store.put_node(run_id, NodeRecord(node=node, status="skipped", attempt=attempt))
        else:
            try:
                with anyio.fail_after(node_def.timeout_seconds):
                    raw_output = await run_workflow_node(
                        node_def,
                        ctx,
                        runtime_factory=self.runtime_factory,
                        workflow=wf,
                    )
                await self._record_node_success(run_id, node, raw_output, node_def, attempt)
            except RequestInput as exc:
                await self._handle_node_interrupt(run_id, node, exc, attempt)
                return
            except Exception as exc:
                if await self._handle_node_exception(run_id, node, node_def, exc, attempt):
                    return

        service = self._queue_service()
        await service.enqueue(advance_workflow, run_id=run_id, queue=self._queue)

    async def _record_node_success(
        self,
        run_id: str,
        node: str,
        raw_output: Any,
        node_def: WorkflowNode,
        attempt: int,
    ) -> None:
        """Validate and persist a completed node outcome unless the run already terminated."""
        latest_run = await self.store.get_run_record(run_id)
        if latest_run is None or latest_run.status in ("completed", "failed", "cancelled"):
            return
        if isinstance(raw_output, RouteDecision):
            unwrapped_output = raw_output.output
            routes: tuple[str, ...] | None = _iter_route_targets(raw_output.routes)
        else:
            unwrapped_output = raw_output
            routes = None
        _validate_node_output(node_def, unwrapped_output)
        try:
            await self.store.put_node(
                run_id,
                NodeRecord(
                    node=node,
                    status="completed",
                    output=unwrapped_output,
                    attempt=attempt,
                    routes=routes,
                ),
            )
        except (TypeError, msgspec.EncodeError, SerializationException):
            await self.store.put_node(
                run_id,
                NodeRecord(
                    node=node,
                    status="failed",
                    output=None,
                    error="TypeError: node output is not JSON serializable",
                    attempt=attempt,
                ),
            )

    async def _handle_node_interrupt(
        self,
        run_id: str,
        node: str,
        exc: RequestInput,
        attempt: int,
    ) -> None:
        """Publish the pause on the node key without replacing the shared run state."""
        latest_run = await self.store.get_run_record(run_id)
        if latest_run is None or latest_run.status in ("completed", "failed", "cancelled"):
            return
        if exc.response_schema is not None:
            self._interrupt_schemas[run_id, exc.interrupt_id] = exc.response_schema
        schema_name = (
            f"{exc.response_schema.__module__}.{exc.response_schema.__qualname__}"
            if exc.response_schema is not None
            else None
        )
        interrupt = WorkflowInterrupt(
            interrupt_id=exc.interrupt_id,
            node=node,
            message=exc.message,
            payload=dict(exc.payload),
            rerun_on_resume=exc.rerun_on_resume,
            response_schema_name=schema_name,
        )
        await self.store.put_interrupt(run_id, interrupt)
        await self.store.put_node(
            run_id, NodeRecord(node=node, status="paused", attempt=attempt, interrupt_id=exc.interrupt_id)
        )

    async def _enqueue_retry(self, service: "QueueService", run_id: str, record: NodeRecord) -> None:
        """Schedule the stored attempt at its original deadline, retaining any live reservation."""
        delay = (record.next_retry_at or 0) - time.time()
        await service.enqueue(
            execute_workflow_node,
            run_id=run_id,
            node=record.node,
            attempt=record.attempt,
            key=_node_task_key(run_id, record.node, record.attempt),
            run_after=delay if delay > 0 else None,
            queue=self._queue,
        )

    async def _handle_node_exception(
        self,
        run_id: str,
        node: str,
        node_def: WorkflowNode,
        exc: Exception,
        attempt: int,
    ) -> bool:
        """Schedule an attempt-scoped retry or record terminal failure.

        Returns:
            True when a retry was scheduled (or run already terminated), False when
            terminal failure was written and `advance_workflow` should be enqueued.
        """
        latest_run = await self.store.get_run_record(run_id)
        if latest_run is None or latest_run.status in ("completed", "failed", "cancelled"):
            return True
        error_text = f"{type(exc).__name__}: {exc}"
        if node_def.retry is not None and node_def.retry.should_retry(exc, attempt):
            await self.store.put_attempt(
                run_id,
                NodeRecord(
                    node=node,
                    status="failed",
                    output=None,
                    error=error_text,
                    attempt=attempt,
                ),
            )
            record = NodeRecord(
                node=node,
                status="retrying",
                attempt=attempt + 1,
                next_retry_at=time.time() + node_def.retry.get_retry_delay(attempt),
            )
            await self.store.put_node(run_id, record)
            await self._enqueue_retry(self._queue_service(), run_id, record)
            return True
        await self.store.put_node(
            run_id,
            NodeRecord(
                node=node,
                status="failed",
                output=None,
                error=error_text,
                attempt=attempt,
            ),
        )
        return False

    async def resume(self, run_id: str, inputs: dict[str, Any] | None = None) -> RunStatus:
        """Resume a paused workflow run using human-in-the-loop inputs.

        Args:
            run_id: Unique workflow run identifier.
            inputs: Optional mapping of `interrupt_id` or unambiguous `node` name to
                supplied input values.

        Returns:
            The resulting RunStatus after processing inputs.

        Raises:
            KeyError: If the workflow run does not exist.
            ValueError: If the run is not paused, an input key is ambiguous, or
                response schema validation fails.
        """
        run = await self.store.get_run(run_id)
        if run is None:
            msg = f"Unknown workflow run: {run_id!r}"
            raise KeyError(msg)
        wf = self.registry.get(run.workflow)
        if run.status != "paused":
            msg = f"Cannot resume workflow '{run.workflow}' from status '{run.status}' (expected 'paused')"
            raise ValueError(msg)

        interrupt_map = await self.store.get_interrupts(run_id, run.pending_interrupts)
        missing = set(run.pending_interrupts).difference(interrupt_map)
        if missing:
            msg = f"Missing pending interrupts for run {run_id!r}: {sorted(missing)}"
            raise ValueError(msg)
        pending_list = [interrupt_map[iid] for iid in run.pending_interrupts]
        node_counts = Counter(intr.node for intr in pending_list)
        resolved, remaining_ids = self._resolve_resume_inputs(run, wf, pending_list, node_counts, dict(inputs or {}))

        service = self._queue_service()
        merged_resume_inputs = dict(run.resume_inputs)
        for intr, validated_val, _, _ in resolved:
            merged_resume_inputs[intr.interrupt_id] = validated_val
            if node_counts[intr.node] == 1:
                merged_resume_inputs[intr.node] = validated_val
        staged = await self.store.set_run_status(
            run_id,
            "paused",
            pending_interrupts=run.pending_interrupts,
            resume_inputs=merged_resume_inputs,
            resolving_interrupts={intr.interrupt_id: routes for intr, _, _, routes in resolved},
        )
        if staged.status != "paused":
            return staged.status
        for intr, _, unwrapped, routes in resolved:
            await self._apply_resolved_interrupt(service, run_id, wf, intr, unwrapped, routes)

        updated_run = await self.store.set_run_status(
            run_id,
            "paused" if remaining_ids else "running",
            pending_interrupts=remaining_ids,
            resolving_interrupts={},
        )
        for intr, *_ in resolved:
            self._interrupt_schemas.pop((run_id, intr.interrupt_id), None)
            try:
                await self.store.delete_interrupt(run_id, intr.interrupt_id)
            except Exception:
                logger.warning("Resolved interrupt cleanup failed; the record will expire by TTL", exc_info=True)
        if updated_run.status != "running":
            return updated_run.status
        await service.enqueue(advance_workflow, run_id=run_id, queue=self._queue)
        if self.watchdog_interval is not None:
            await service.enqueue(
                watch_workflow,
                run_id=run_id,
                tick=1,
                key=f"wf-watchdog:{run_id}:resume:{uuid4().hex[:8]}",
                run_after=self.watchdog_interval,
                queue=self._queue,
            )
        latest = await self.store.get_run(run_id)
        return latest.status if latest is not None else updated_run.status

    def _resolve_resume_inputs(
        self,
        run: WorkflowRun,
        workflow: DynamicWorkflow,
        pending_list: list[WorkflowInterrupt],
        node_counts: Counter[str],
        supplied: dict[str, Any],
    ) -> tuple[list[tuple[WorkflowInterrupt, Any, Any, tuple[str, ...] | None]], list[str]]:
        """Match and validate supplied resume inputs against pending interrupts."""
        wf_schemas = self.registry.get_response_schemas(workflow.name)
        resolved: list[tuple[WorkflowInterrupt, Any, Any, tuple[str, ...] | None]] = []
        remaining_ids: list[str] = []

        for intr in pending_list:
            if intr.interrupt_id in run.resolving_interrupts:
                saved = run.resume_inputs[intr.interrupt_id]
                routes = run.resolving_interrupts[intr.interrupt_id]
                resolved.append((intr, saved, saved["output"] if routes is not None else saved, routes))
                continue
            if intr.interrupt_id in supplied:
                raw_val = supplied[intr.interrupt_id]
            elif intr.node in supplied:
                if node_counts[intr.node] > 1:
                    msg = (
                        f"Ambiguous resume input for node '{intr.node}': "
                        "multiple pending interrupts share this node; provide interrupt_id"
                    )
                    raise ValueError(msg)
                raw_val = supplied[intr.node]
            else:
                remaining_ids.append(intr.interrupt_id)
                continue

            validated_val = self._validate_interrupt_input(run.run_id, intr, raw_val, wf_schemas)
            if isinstance(validated_val, RouteDecision):
                unwrapped = validated_val.output
                routes = _iter_route_targets(validated_val.routes)
            else:
                unwrapped = validated_val
                routes = None

            if not intr.rerun_on_resume and intr.node in workflow.nodes:
                _validate_node_output(workflow.nodes[intr.node], unwrapped)
            resolved.append((intr, validated_val, unwrapped, routes))

        return resolved, remaining_ids

    def _validate_interrupt_input(
        self,
        run_id: str,
        intr: WorkflowInterrupt,
        raw_val: Any,
        wf_schemas: Mapping[str, type[Any]],
    ) -> Any:
        """Validate raw resume input against in-memory or workflow-registered response schema."""
        schema = self._interrupt_schemas.get((run_id, intr.interrupt_id))
        if schema is None and intr.response_schema_name is not None:
            matches = {
                candidate
                for candidate in wf_schemas.values()
                if intr.response_schema_name
                in (candidate.__qualname__, f"{candidate.__module__}.{candidate.__qualname__}")
            }
            if len(matches) > 1:
                msg = f"Ambiguous response_schema {intr.response_schema_name!r} for interrupt {intr.interrupt_id!r}"
                raise ValueError(msg)
            schema = next(iter(matches), None)
            if schema is None:
                msg = f"Unknown response_schema {intr.response_schema_name!r} for interrupt {intr.interrupt_id!r}"
                raise ValueError(msg)
        if schema is None:
            return raw_val
        try:
            return msgspec.convert(raw_val, schema)
        except msgspec.ValidationError as exc:
            target_label = intr.node or intr.interrupt_id
            msg = f"Resume input for '{target_label}' failed response_schema validation: {exc}"
            raise ValueError(msg) from exc

    async def _apply_resolved_interrupt(
        self,
        service: "QueueService",
        run_id: str,
        workflow: DynamicWorkflow,
        intr: WorkflowInterrupt,
        unwrapped: Any,
        routes: tuple[str, ...] | None,
    ) -> None:
        """Clear or commit a node before removing its pending interrupt."""
        existing_node = await self.store.get_node(run_id, intr.node)
        if intr.rerun_on_resume:
            await self.store.clear_node(run_id, intr.node)
            await _reset_node_attempt_identities(
                service,
                run_id,
                intr.node,
                workflow.nodes.get(intr.node),
                existing_node,
            )
            return
        attempt = existing_node.attempt if existing_node is not None else 1
        await self.store.put_node(
            run_id,
            NodeRecord(
                node=intr.node,
                status="completed",
                output=unwrapped,
                attempt=attempt,
                routes=routes,
            ),
        )

    async def cancel(self, run_id: str, *, reason: str | None = None) -> RunStatus:
        """Cancel a non-terminal workflow run and release node task reservations.

        Args:
            run_id: Unique workflow run identifier.
            reason: Optional cancellation reason recorded on the run.

        Returns:
            The terminal RunStatus (`cancelled`, or existing terminal status).

        Raises:
            KeyError: If the workflow run does not exist.
        """
        run = await self.store.get_run_record(run_id)
        if run is None:
            msg = f"Unknown workflow run: {run_id!r}"
            raise KeyError(msg)
        if run.status in ("completed", "failed", "cancelled"):
            return run.status

        updated_run = await self.store.set_run_status(run_id, "cancelled", cancel_reason=reason)
        wf = self.registry.get(run.workflow)
        nodes = await self.store.get_nodes(run_id, wf.nodes.keys())
        service = self._queue_service()
        await self._reset_node_identities(service, run_id, wf, nodes)
        return updated_run.status

    async def watch(self, run_id: str, tick: int = 1) -> RunStatus | None:
        """Execute one watchdog tick for a durable run.

        Args:
            run_id: Unique workflow run identifier.
            tick: Current tick iteration number.

        Returns:
            The resulting RunStatus, or None if run does not exist.
        """
        run = await self.store.get_run_record(run_id)
        if run is None:
            return None
        if run.status in ("completed", "failed", "cancelled", "paused"):
            return run.status

        service = self._queue_service()
        if time.time() - run.created_at >= self.run_timeout_seconds:
            wf = self.registry.get(run.workflow)
            nodes = await self.store.get_nodes(run_id, wf.nodes)
            self.store.restore_interrupts(run, nodes)
            if run.pending_interrupts:
                return "paused"
            updated_run = await self.store.set_run_status(run_id, "failed", error="workflow timed out")
            await self._reset_node_identities(service, run_id, wf, nodes)
            return updated_run.status

        current_status = await self.advance(run_id)
        if current_status == "running" and self.watchdog_interval is not None:
            await service.enqueue(
                watch_workflow,
                run_id=run_id,
                tick=tick + 1,
                key=f"wf-watchdog:{run_id}:{tick + 1}",
                run_after=self.watchdog_interval,
                queue=self._queue,
            )
        return current_status

    async def _reset_node_identities(
        self,
        service: "QueueService",
        run_id: str,
        workflow: DynamicWorkflow,
        nodes: Mapping[str, NodeRecord],
    ) -> None:
        """Reset attempt-scoped task reservations for all nodes in a workflow run."""
        for name, node_def in workflow.nodes.items():
            await _reset_node_attempt_identities(service, run_id, name, node_def, nodes.get(name))

    def _capture_app(self, app: "Litestar") -> None:
        """Remember the started application so queue services resolve from its state."""
        self._app = app

    def _provide_engine(self) -> "DurableWorkflowEngine":
        """Return this engine for the ``workflow_engine`` dependency."""
        return self

    def _queue_service(self) -> "QueueService":
        """Return the queue service of the application's ``QueuePlugin``.

        After application startup this is the service bound to app state: the
        web process's opened service, or the worker's own service in standalone
        worker processes (litestar-queues enters the application lifespan there).
        Without a started application, the plugin builds a service bound to its
        configured backend.

        Raises:
            ImproperlyConfiguredException: If the engine was never registered as a plugin.
        """
        if self._queue_plugin is None:
            msg = "DurableWorkflowEngine is not registered; add it to Litestar(plugins=[...]) next to QueuePlugin"
            raise ImproperlyConfiguredException(msg)
        if self._app is not None:
            return self._queue_plugin.config.get_service(self._app.state)
        return self._queue_plugin.get_service()


@task(ADVANCE_TASK, queue="workflow", retries=3)
async def advance_workflow(run_id: str, workflow_engine: DurableWorkflowEngine) -> str | None:
    """Advance one durable run.

    Args:
        run_id: Unique workflow run identifier.
        workflow_engine: Injected DurableWorkflowEngine instance.

    Returns:
        The updated run status string, or None.
    """
    return await workflow_engine.advance(run_id)


@task(EXECUTE_NODE_TASK, queue="workflow", retries=0, unique_until="forever", unique_by="arguments")
async def execute_workflow_node(
    run_id: str,
    node: str,
    workflow_engine: DurableWorkflowEngine,
    attempt: int = 1,
) -> None:
    """Execute one node attempt of one durable run.

    Args:
        run_id: Unique workflow run identifier.
        node: Node name to execute.
        workflow_engine: Injected DurableWorkflowEngine instance.
        attempt: 1-based execution attempt number.
    """
    await workflow_engine.execute_node(run_id, node, attempt=attempt)


@task(WATCHDOG_TASK, queue="workflow", retries=3)
async def watch_workflow(run_id: str, tick: int, workflow_engine: DurableWorkflowEngine) -> str | None:
    """Re-advance a non-terminal run and schedule the next tick.

    Args:
        run_id: Unique workflow run identifier.
        tick: Current tick iteration number.
        workflow_engine: Injected DurableWorkflowEngine instance.

    Returns:
        The updated run status string, or None.
    """
    return await workflow_engine.watch(run_id, tick)

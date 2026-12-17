"""Store-backed workflow run and node records with single-writer keys."""

import time
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

import anyio
import msgspec

from litestar_mcp.agent.workflow import StepResult, StepStatus, WorkflowContext
from litestar_mcp.core.serialization import decode_json, encode_json

if TYPE_CHECKING:
    from litestar.stores.base import Store

__all__ = (
    "NodeRecord",
    "NodeStatus",
    "RunStatus",
    "WorkflowInterrupt",
    "WorkflowRun",
    "WorkflowStore",
)

RunStatus = Literal["running", "paused", "completed", "failed", "cancelled"]
NodeStatus = StepStatus | Literal["retrying"]


class WorkflowInterrupt(msgspec.Struct, kw_only=True):
    """Durable human-in-the-loop interrupt record persisted for a paused workflow run."""

    interrupt_id: str
    """Unique identifier of the interrupt request."""
    node: str
    """Name of the workflow node that requested human-in-the-loop input."""
    message: str = ""
    """Human-readable prompt or instruction describing the requested input."""
    payload: dict[str, Any] = msgspec.field(default_factory=dict)
    """JSON-serializable metadata payload attached to the interrupt."""
    rerun_on_resume: bool = False
    """When True, clears and re-executes the node on resume; when False, uses resume input as output."""
    response_schema_name: str | None = None
    """Optional qualified name of the response schema registered for cross-process validation."""
    created_at: float = msgspec.field(default_factory=time.time)
    """Unix epoch timestamp (seconds) when the interrupt was created."""


class WorkflowRun(msgspec.Struct, kw_only=True):
    """Durable state of one workflow run."""

    run_id: str
    """Unique identifier of the workflow run."""
    workflow: str
    """Name of the `DynamicWorkflow` definition being executed."""
    state: dict[str, Any] = msgspec.field(default_factory=dict)
    """Initial workflow state persisted when the run was created."""
    status: RunStatus = "running"
    """Current lifecycle status of the workflow run (`running`, `paused`, `completed`, `failed`, or `cancelled`)."""
    error: str | None = None
    """Optional error description recorded when `status` transitions to `failed`."""
    created_at: float = msgspec.field(default_factory=time.time)
    """Unix epoch timestamp (seconds) when the workflow run was created."""
    node_names: tuple[str, ...] = ()
    """Graph order used to discover paused nodes without listing store keys."""
    pending_interrupts: list[str] = msgspec.field(default_factory=list)
    """Ordered list of unresolved interrupt identifiers awaiting human-in-the-loop input."""
    resume_inputs: dict[str, Any] = msgspec.field(default_factory=dict)
    """Validated resume inputs keyed by `interrupt_id` and unambiguous node name."""
    resolving_interrupts: dict[str, tuple[str, ...] | None] = msgspec.field(default_factory=dict)
    """Validated interrupt IDs and optional routes awaiting durable node updates."""
    cancel_reason: str | None = None
    """Optional cancellation reason recorded when `status` transitions to `cancelled`."""


class NodeRecord(msgspec.Struct, kw_only=True):
    """Durable execution outcome or retry state of one node in one run."""

    node: str
    """Name of the workflow node within the DAG."""
    status: NodeStatus
    """Node execution status (`completed`, `skipped`, `failed`, `paused`, `cancelled`, or `retrying`)."""
    output: Any = None
    """JSON-serializable output produced by the node when completed."""
    error: str | None = None
    """Optional error description recorded when the node failed."""
    attempt: int = 1
    """1-based execution attempt number recorded for this node."""
    next_retry_at: float | None = None
    """Unix epoch timestamp (seconds) scheduled for the next retry when `status` is `retrying`."""
    visit_count: int = 1
    """Execution visit count for bounded routed cycle tracking."""
    interrupt_id: str | None = None
    """Identifier of the pending interrupt when this node is paused."""
    routes: tuple[str, ...] | None = None
    """Optional selected route keys when the node returned a `RouteDecision`."""


class WorkflowStore:
    """Store-backed run and node records with single-writer keys."""

    def __init__(
        self,
        store: "Store",
        *,
        ttl_seconds: int = 86_400,
        key_prefix: str = "litestar_mcp:workflow",
    ) -> None:
        """Initialize WorkflowStore with backing Store and configuration."""
        self.store = store
        self.ttl_seconds = ttl_seconds
        self.key_prefix = key_prefix

    def _run_key(self, run_id: str) -> str:
        """Construct the Store key for a workflow run record."""
        return f"{self.key_prefix}:{run_id}:run"

    def _node_key(self, run_id: str, node: str) -> str:
        """Construct the Store key for a node record."""
        return f"{self.key_prefix}:{run_id}:node:{node}"

    def _interrupt_key(self, run_id: str, interrupt_id: str) -> str:
        """Construct the Store key for a workflow interrupt record."""
        return f"{self.key_prefix}:{run_id}:interrupt:{interrupt_id}"

    def _attempt_key(self, run_id: str, node: str, attempt: int) -> str:
        """Construct the Store key for a node retry attempt diagnostic record."""
        return f"{self.key_prefix}:{run_id}:node:{node}:attempt:{attempt}"

    async def create_run(self, run: WorkflowRun) -> None:
        """Create a new durable workflow run record.

        Args:
            run: WorkflowRun record to persist.

        Raises:
            ValueError: If a run with the same run_id already exists.
        """
        run_key = self._run_key(run.run_id)
        if await self.store.exists(run_key):
            msg = f"Workflow run '{run.run_id}' already exists"
            raise ValueError(msg)
        payload = encode_json(run)
        await self.store.set(run_key, payload, expires_in=self.ttl_seconds)

    async def get_run(self, run_id: str) -> WorkflowRun | None:
        """Retrieve a workflow run record by run_id.

        Args:
            run_id: Unique workflow run identifier.

        Returns:
            The decoded WorkflowRun record or None if not found.
        """
        run = await self.get_run_record(run_id)
        if run is not None and run.node_names and run.status in ("running", "paused"):
            nodes = await self.get_nodes(run_id, run.node_names)
            self.restore_interrupts(run, nodes)
        return run

    async def get_run_record(self, run_id: str) -> WorkflowRun | None:
        """Load only the run key for terminal checks or callers already fetching nodes."""
        data = await self.store.get(self._run_key(run_id))
        if data is None:
            return None
        return decode_json(data, target_type=WorkflowRun)

    @staticmethod
    def restore_interrupts(run: WorkflowRun, nodes: Mapping[str, NodeRecord]) -> None:
        """Rebuild active pauses from node-owned requests and unfinished resolution writes."""
        if run.status not in ("running", "paused"):
            return
        pending = dict.fromkeys(run.resolving_interrupts)
        for name in run.node_names or nodes.keys():
            record = nodes.get(name)
            if record is not None and record.status == "paused" and record.interrupt_id is not None:
                pending[record.interrupt_id] = None
        run.pending_interrupts = list(pending)
        run.status = "paused" if pending else "running"

    async def set_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
        cancel_reason: str | None = None,
        pending_interrupts: list[str] | None = None,
        resume_inputs: dict[str, Any] | None = None,
        resolving_interrupts: dict[str, tuple[str, ...] | None] | None = None,
    ) -> WorkflowRun:
        """Update the status and optional metadata of a workflow run.

        Terminal statuses (`completed`, `failed`, and `cancelled`) are monotonic and
        will not be overwritten by subsequent calls. `paused` is non-terminal and
        transitions cleanly to `running`, `cancelled`, or `failed`.

        Args:
            run_id: Unique workflow run identifier.
            status: New RunStatus for the run.
            error: Optional error message when transitioning to failed.
            cancel_reason: Optional reason recorded when transitioning to cancelled.
            pending_interrupts: Optional replacement list of active interrupt IDs.
            resume_inputs: Optional replacement mapping of validated resume inputs.
            resolving_interrupts: Optional validated interrupts awaiting node updates.

        Returns:
            The updated (or unchanged terminal) WorkflowRun record.

        Raises:
            KeyError: If the workflow run does not exist.
        """
        run = await self.get_run_record(run_id)
        if run is None:
            raise KeyError(run_id)
        if run.status in ("completed", "failed", "cancelled"):
            return run
        run.status = status
        run.error = error
        if cancel_reason is not None:
            run.cancel_reason = cancel_reason
        if pending_interrupts is not None:
            run.pending_interrupts = list(pending_interrupts)
        if resume_inputs is not None:
            run.resume_inputs = dict(resume_inputs)
        if resolving_interrupts is not None:
            run.resolving_interrupts = dict(resolving_interrupts)
        payload = encode_json(run)
        await self.store.set(self._run_key(run_id), payload, expires_in=self.ttl_seconds)
        return run

    async def put_node(self, run_id: str, record: NodeRecord) -> None:
        """Persist a node record for a workflow run.

        Encodes output first, propagating serialization errors. Terminal node records
        (`completed`, `skipped`, `failed`, `cancelled`) are write-once and will not be
        overwritten, while non-terminal (`retrying`, `paused`) records can transition.

        Args:
            run_id: Unique workflow run identifier.
            record: NodeRecord to store.
        """
        payload = encode_json(record)
        node_key = self._node_key(run_id, record.node)
        existing = await self.get_node(run_id, record.node)
        if existing is not None:
            if existing.status not in ("retrying", "paused"):
                return
            if existing.status == "retrying" and record.status == "retrying" and record.attempt <= existing.attempt:
                return
            if existing.status == "paused" and record.status == "paused":
                return
        await self.store.set(node_key, payload, expires_in=self.ttl_seconds)

    async def clear_node(self, run_id: str, node: str) -> None:
        """Delete a persisted node record so a resumed node can re-execute.

        Args:
            run_id: Unique workflow run identifier.
            node: Node name to clear.
        """
        await self.store.delete(self._node_key(run_id, node))

    async def get_node(self, run_id: str, node: str) -> NodeRecord | None:
        """Retrieve a node record by run_id and node name.

        Args:
            run_id: Unique workflow run identifier.
            node: Node name.

        Returns:
            The decoded NodeRecord or None if not found.
        """
        node_key = self._node_key(run_id, node)
        data = await self.store.get(node_key)
        if data is None:
            return None
        return decode_json(data, target_type=NodeRecord)

    async def get_nodes(self, run_id: str, names: Iterable[str]) -> dict[str, NodeRecord]:
        """Retrieve multiple node records by names.

        Args:
            run_id: Unique workflow run identifier.
            names: Iterable of node names to fetch.

        Returns:
            Dictionary mapping node names to their decoded NodeRecord instances.
        """
        name_list = list(names)
        if not name_list:
            return {}

        results: dict[str, NodeRecord] = {}

        async def _fetch(node_name: str) -> None:
            record = await self.get_node(run_id, node_name)
            if record is not None:
                results[node_name] = record

        async with anyio.create_task_group() as tg:
            for node_name in name_list:
                tg.start_soon(_fetch, node_name)
        return results

    async def put_interrupt(self, run_id: str, interrupt: WorkflowInterrupt) -> None:
        """Persist a WorkflowInterrupt record under its single-writer key.

        Args:
            run_id: Unique workflow run identifier.
            interrupt: WorkflowInterrupt record to store.
        """
        payload = encode_json(interrupt)
        await self.store.set(
            self._interrupt_key(run_id, interrupt.interrupt_id),
            payload,
            expires_in=self.ttl_seconds,
        )

    async def get_interrupt(self, run_id: str, interrupt_id: str) -> WorkflowInterrupt | None:
        """Retrieve a WorkflowInterrupt record by run_id and interrupt_id.

        Args:
            run_id: Unique workflow run identifier.
            interrupt_id: Unique interrupt identifier.

        Returns:
            The decoded WorkflowInterrupt record or None if not found.
        """
        data = await self.store.get(self._interrupt_key(run_id, interrupt_id))
        if data is None:
            return None
        return decode_json(data, target_type=WorkflowInterrupt)

    async def get_interrupts(self, run_id: str, interrupt_ids: Iterable[str]) -> dict[str, WorkflowInterrupt]:
        """Retrieve multiple WorkflowInterrupt records by explicit identifiers.

        Args:
            run_id: Unique workflow run identifier.
            interrupt_ids: Iterable of interrupt identifiers to fetch.

        Returns:
            Dictionary mapping interrupt_id to decoded WorkflowInterrupt instances.
        """
        id_list = list(interrupt_ids)
        if not id_list:
            return {}

        results: dict[str, WorkflowInterrupt] = {}

        async def _fetch(interrupt_id: str) -> None:
            record = await self.get_interrupt(run_id, interrupt_id)
            if record is not None:
                results[interrupt_id] = record

        async with anyio.create_task_group() as tg:
            for interrupt_id in id_list:
                tg.start_soon(_fetch, interrupt_id)
        return results

    async def delete_interrupt(self, run_id: str, interrupt_id: str) -> None:
        """Delete a resolved WorkflowInterrupt record from the Store.

        Args:
            run_id: Unique workflow run identifier.
            interrupt_id: Unique interrupt identifier to remove.
        """
        await self.store.delete(self._interrupt_key(run_id, interrupt_id))

    async def put_attempt(self, run_id: str, record: NodeRecord) -> None:
        """Persist an attempt-scoped node diagnostic record with Store TTL.

        Args:
            run_id: Unique workflow run identifier.
            record: Attempt-scoped NodeRecord diagnostics to store.
        """
        payload = encode_json(record)
        await self.store.set(
            self._attempt_key(run_id, record.node, record.attempt),
            payload,
            expires_in=self.ttl_seconds,
        )

    async def get_attempt(self, run_id: str, node: str, attempt: int) -> NodeRecord | None:
        """Retrieve an attempt-scoped NodeRecord by run_id, node name, and attempt number.

        Args:
            run_id: Unique workflow run identifier.
            node: Node name.
            attempt: 1-based attempt number.

        Returns:
            The decoded NodeRecord or None if not found.
        """
        data = await self.store.get(self._attempt_key(run_id, node, attempt))
        if data is None:
            return None
        return decode_json(data, target_type=NodeRecord)

    def to_context(
        self,
        run: WorkflowRun,
        nodes: Mapping[str, NodeRecord],
    ) -> WorkflowContext:
        """Reconstruct an in-process WorkflowContext from durable run and node records.

        Omits non-terminal `retrying` records from `step_results` so downstream
        `should_skip` evaluations do not treat in-flight retries as failed.

        Args:
            run: WorkflowRun record providing run_id, status, resume_inputs, and initial state.
            nodes: Mapping of node names to NodeRecord outcomes.

        Returns:
            Reconstructed WorkflowContext instance.
        """
        step_results: dict[str, StepResult] = {}
        node_outputs: dict[str, Any] = {}
        visit_counts: dict[str, int] = {}
        for name, record in nodes.items():
            if record.status == "retrying":
                continue
            step_results[name] = StepResult(
                node_name=name,
                status=record.status,
                output=record.output,
                error=record.error,
            )
            visit_counts[name] = record.visit_count
            if record.status == "completed":
                node_outputs[name] = record.output
        return WorkflowContext(
            run_id=run.run_id,
            state=dict(run.state),
            node_outputs=node_outputs,
            step_results=step_results,
            visit_counts=visit_counts,
            status=run.status,
            resume_inputs=dict(run.resume_inputs),
        )

"""Unit tests for WorkflowStore, durable run models, and DurableWorkflowEngine."""

from datetime import datetime, timedelta, timezone
from typing import Any, cast

import anyio
import msgspec
import pytest

pytest.importorskip("litestar_queues")

from litestar import Litestar
from litestar.exceptions import ImproperlyConfiguredException
from litestar.stores.memory import MemoryStore
from litestar.testing import AsyncTestClient
from litestar_queues import QueueConfig, QueuePlugin, QueueService, WorkerConfig
from litestar_queues.worker import Worker

from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.spec import Agent
from litestar_mcp.agent.workflow import (
    DynamicWorkflow,
    JoinNode,
    RequestInput,
    RetryConfig,
    RouteDecision,
    StepResult,
    WorkflowContext,
    WorkflowNode,
)
from litestar_mcp.queues.dependencies import TaskDependencyChain
from litestar_mcp.queues.workflow import (
    DurableWorkflowEngine,
    WorkflowRegistry,
    execute_workflow_node,
    watch_workflow,
)
from litestar_mcp.queues.workflow_store import (
    NodeRecord,
    WorkflowInterrupt,
    WorkflowRun,
    WorkflowStore,
)


class RecordingStore(MemoryStore):
    """MemoryStore subclass that records every set call with its expires_in argument."""

    def __init__(self) -> None:
        """Initialize RecordingStore."""
        super().__init__()
        self.set_calls: list[tuple[str, int | timedelta | None]] = []

    async def set(
        self,
        key: str,
        value: str | bytes,
        expires_in: int | timedelta | None = None,
    ) -> None:
        """Record key and expires_in before delegating to superclass."""
        self.set_calls.append((key, expires_in))
        await super().set(key, value, expires_in=expires_in)


def _make_engine_and_app(
    workflows: list[DynamicWorkflow],
    runtime_factory: Any = None,
    watchdog_interval: float | None = 30.0,
    run_timeout_seconds: float = 86_400.0,
    execution_backend: Any = "local",
) -> tuple[Litestar, DurableWorkflowEngine, QueuePlugin]:
    """Create a Litestar test application with DurableWorkflowEngine registered next to QueuePlugin."""
    engine = DurableWorkflowEngine(
        workflows,
        runtime_factory=runtime_factory,
        watchdog_interval=watchdog_interval,
        run_timeout_seconds=run_timeout_seconds,
    )
    plugin = QueuePlugin(
        QueueConfig(
            queue_backend="memory", execution_backend=execution_backend, worker=WorkerConfig(placement="external")
        ),
    )
    app = Litestar(plugins=[plugin, engine])
    return app, engine, plugin


async def _drain(service: QueueService, config: WorkerConfig, engine: DurableWorkflowEngine, run_id: str) -> None:
    """Drain queue tasks until workflow run reaches a terminal state or timeout."""
    worker = Worker(service, config)
    for _ in range(50):
        run, _ = await engine.snapshot(run_id)
        if run.status != "running":
            break
        await worker.run_once()
        await anyio.sleep(0.01)
    await worker.stop()


async def _drain_worker_steps(service: QueueService, config: WorkerConfig, steps: int = 10) -> None:
    """Run a fixed number of worker cycles to flush queued tasks."""
    worker = Worker(service, config)
    for _ in range(steps):
        await worker.run_once()
        await anyio.sleep(0.005)
    await worker.stop()


async def _assert_identities_absent(service: QueueService, keys: tuple[str, ...]) -> None:
    """Assert that every specified task identity key has been released."""
    for key in keys:
        assert await service.get_task_identity(key) is None


@pytest.mark.anyio
async def test_workflow_store_round_trip() -> None:
    """WorkflowRun and NodeRecord instances round trip cleanly through WorkflowStore."""
    store = MemoryStore()
    wf_store = WorkflowStore(store=store, ttl_seconds=3600)

    run = WorkflowRun(
        run_id="run-1",
        workflow="etl",
        state={"raw_input": 123},
    )
    await wf_store.create_run(run)

    loaded_run = await wf_store.get_run("run-1")
    assert loaded_run is not None
    assert loaded_run.run_id == "run-1"
    assert loaded_run.workflow == "etl"
    assert loaded_run.state == {"raw_input": 123}
    assert loaded_run.status == "running"
    assert loaded_run.error is None

    node_extract = NodeRecord(node="extract", status="completed", output={"rows": 10})
    node_transform = NodeRecord(node="transform", status="completed", output={"cleaned": 10})
    await wf_store.put_node("run-1", node_extract)
    await wf_store.put_node("run-1", node_transform)

    single_node = await wf_store.get_node("run-1", "extract")
    assert single_node is not None
    assert single_node.node == "extract"
    assert single_node.status == "completed"
    assert single_node.output == {"rows": 10}

    nodes = await wf_store.get_nodes("run-1", ["extract", "transform", "load"])
    assert set(nodes.keys()) == {"extract", "transform"}
    assert nodes["extract"].output == {"rows": 10}
    assert nodes["transform"].output == {"cleaned": 10}


@pytest.mark.anyio
async def test_set_run_status_is_monotonic() -> None:
    """Terminal run status never moves to another status."""
    store = MemoryStore()
    wf_store = WorkflowStore(store=store)

    run = WorkflowRun(run_id="run-mono", workflow="pipeline")
    await wf_store.create_run(run)

    completed_run = await wf_store.set_run_status("run-mono", "completed")
    assert completed_run.status == "completed"

    second_run = await wf_store.set_run_status("run-mono", "failed", error="late failure")
    assert second_run.status == "completed"
    assert second_run.error is None

    persisted = await wf_store.get_run("run-mono")
    assert persisted is not None
    assert persisted.status == "completed"
    assert persisted.error is None


@pytest.mark.anyio
async def test_put_node_is_write_once() -> None:
    """Subsequent put_node calls for the same node do not overwrite existing records."""
    store = MemoryStore()
    wf_store = WorkflowStore(store=store)

    run = WorkflowRun(run_id="run-once", workflow="pipeline")
    await wf_store.create_run(run)

    first_record = NodeRecord(node="n1", status="completed", output="initial")
    await wf_store.put_node("run-once", first_record)

    duplicate_record = NodeRecord(node="n1", status="failed", error="retry failed")
    await wf_store.put_node("run-once", duplicate_record)

    loaded = await wf_store.get_node("run-once", "n1")
    assert loaded is not None
    assert loaded.status == "completed"
    assert loaded.output == "initial"
    assert loaded.error is None


@pytest.mark.anyio
async def test_put_node_rejects_unserializable_output() -> None:
    """put_node propagates encoding errors for non-JSON-serializable outputs."""
    store = MemoryStore()
    wf_store = WorkflowStore(store=store)

    run = WorkflowRun(run_id="run-err", workflow="pipeline")
    await wf_store.create_run(run)

    bad_record = NodeRecord(node="bad", status="completed", output=object())
    with pytest.raises((TypeError, Exception)):
        await wf_store.put_node("run-err", bad_record)


@pytest.mark.anyio
async def test_every_set_has_ttl() -> None:
    """Every write to the underlying Store carries expires_in equal to ttl_seconds."""
    recording_store = RecordingStore()
    wf_store = WorkflowStore(store=recording_store, ttl_seconds=1200)

    run = WorkflowRun(run_id="run-ttl", workflow="pipeline")
    await wf_store.create_run(run)
    await wf_store.set_run_status("run-ttl", "running")
    await wf_store.put_node("run-ttl", NodeRecord(node="n1", status="completed"))

    assert len(recording_store.set_calls) == 3
    for _key, expires_in in recording_store.set_calls:
        assert expires_in == 1200


@pytest.mark.anyio
def test_to_context_matches_in_process_contract() -> None:
    """to_context constructs WorkflowContext matching WorkflowEngine expectations."""
    wf_store = WorkflowStore(store=MemoryStore())

    run = WorkflowRun(
        run_id="run-ctx",
        workflow="pipeline",
        state={"initial": 42},
    )
    nodes = {
        "step_ok": NodeRecord(node="step_ok", status="completed", output="val1"),
        "step_skip": NodeRecord(node="step_skip", status="skipped", output=None),
        "step_fail": NodeRecord(node="step_fail", status="failed", output=None, error="boom"),
    }

    ctx = wf_store.to_context(run, nodes)
    assert isinstance(ctx, WorkflowContext)
    assert ctx.run_id == "run-ctx"
    assert ctx.state == {"initial": 42}
    assert ctx.node_outputs == {"step_ok": "val1"}

    assert len(ctx.step_results) == 3
    ok_res = ctx.step_results["step_ok"]
    assert isinstance(ok_res, StepResult)
    assert ok_res.node_name == "step_ok"
    assert ok_res.status == "completed"
    assert ok_res.output == "val1"
    assert ok_res.error is None

    skip_res = ctx.step_results["step_skip"]
    assert skip_res.status == "skipped"
    assert skip_res.output is None

    fail_res = ctx.step_results["step_fail"]
    assert fail_res.status == "failed"
    assert fail_res.output is None
    assert fail_res.error == "boom"


@pytest.mark.anyio
async def test_duplicate_run_rejected() -> None:
    """create_run raises ValueError if a run with the given run_id already exists."""
    store = MemoryStore()
    wf_store = WorkflowStore(store=store)

    run = WorkflowRun(run_id="dup-run", workflow="pipeline")
    await wf_store.create_run(run)

    with pytest.raises(ValueError, match="already exists"):
        await wf_store.create_run(run)


@pytest.mark.anyio
async def test_durable_run_completes_dag() -> None:
    """DAG runs to completion across worker steps and aggregates state."""
    counters = {"a": 0, "b": 0, "c": 0, "d": 0}

    def _step_a(c: WorkflowContext) -> int:
        counters["a"] += 1
        return 10

    def _step_b(c: WorkflowContext) -> int:
        counters["b"] += 1
        return int(c.node_outputs["a"]) * 2

    def _step_c(c: WorkflowContext) -> int:
        counters["c"] += 1
        return int(c.node_outputs["a"]) + 5

    def _step_d(c: WorkflowContext) -> int:
        counters["d"] += 1
        return int(c.node_outputs["b"]) + int(c.node_outputs["c"])

    wf = DynamicWorkflow(name="dag")
    wf.add_node("a", handler=_step_a)
    wf.add_node("b", handler=_step_b, depends_on=["a"])
    wf.add_node("c", handler=_step_c, depends_on=["a"])
    wf.add_node("d", handler=_step_d, depends_on=["b", "c"])

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("dag")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs == {"a": 10, "b": 20, "c": 15, "d": 35}
        assert counters == {"a": 1, "b": 1, "c": 1, "d": 1}


@pytest.mark.anyio
async def test_duplicate_advance_is_idempotent() -> None:
    """Calling advance multiple times concurrently does not re-execute nodes."""
    counter = {"a": 0}

    def _step_a(c: WorkflowContext) -> str:
        counter["a"] += 1
        return "done"

    wf = DynamicWorkflow(name="single")
    wf.add_node("a", handler=_step_a)

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("single")
        await engine.advance(run_id)
        await engine.advance(run_id)
        await engine.advance(run_id)

        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, _ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert counter["a"] == 1


@pytest.mark.anyio
async def test_failed_node_skips_dependents_and_fails_run() -> None:
    """Failed node causes dependents to skip and marks the run failed."""

    def _step_b(c: WorkflowContext) -> None:
        msg = "boom"
        raise ValueError(msg)

    wf = DynamicWorkflow(name="fail_wf")
    wf.add_node("a", handler=lambda _c: "ok")
    wf.add_node("b", handler=_step_b, depends_on=["a"])
    wf.add_node("d", handler=lambda _c: "never", depends_on=["b"])

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("fail_wf")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == "failed"
        assert run.error is not None
        assert "ValueError: boom" in run.error
        assert ctx.step_results["b"].status == "failed"
        assert ctx.step_results["d"].status == "skipped"


@pytest.mark.anyio
async def test_condition_false_skips() -> None:
    """Node with condition evaluating to False is marked skipped."""
    wf = DynamicWorkflow(name="cond_wf")
    wf.add_node("root", handler=lambda _c: "start")
    wf.add_node(
        WorkflowNode(
            name="optional",
            handler=lambda _c: "not executed",
            depends_on=["root"],
            condition=lambda _c: False,
        )
    )
    wf.add_node("final", handler=lambda _c: "end", depends_on=["optional"])

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("cond_wf")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.step_results["optional"].status == "skipped"
        assert ctx.step_results["final"].status == "skipped"


@pytest.mark.anyio
async def test_agent_node_uses_upstream_output_and_unique_session() -> None:
    """Agent node receives joined upstream outputs and uses scoped session ID."""
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="agent output")]])
    agent = Agent(name="worker_agent", model=model)

    wf = DynamicWorkflow(name="agent_wf")
    wf.add_node("step1", handler=lambda _c: "upstream data")
    wf.add_node("agent_step", agent=agent, depends_on=["step1"])

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("agent_wf")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs["agent_step"] == "agent output"
        node_rec = await engine.store.get_node(run_id, "agent_step")
        assert node_rec is not None
        assert node_rec.output == "agent output"


@pytest.mark.anyio
async def test_redelivered_node_does_not_rerun() -> None:
    """A redelivered node whose record already exists returns immediately."""
    counter = {"a": 0}

    def _step_a(c: WorkflowContext) -> str:
        counter["a"] += 1
        return "val"

    wf = DynamicWorkflow(name="redeliver")
    wf.add_node("a", handler=_step_a)

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("redeliver")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        assert counter["a"] == 1
        await execute_workflow_node(run_id=run_id, node="a", workflow_engine=engine)
        await execute_workflow_node(run_id=run_id, node="a", workflow_engine=engine)
        assert counter["a"] == 1


@pytest.mark.anyio
async def test_unserializable_output_fails_node() -> None:
    """Node producing non-JSON-serializable output is marked failed."""
    wf = DynamicWorkflow(name="unserializable")
    wf.add_node("bad_node", handler=lambda _c: object())

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("unserializable")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == "failed"
        assert ctx.step_results["bad_node"].status == "failed"
        assert "not JSON serializable" in str(ctx.step_results["bad_node"].error)


@pytest.mark.anyio
async def test_reservations_released_on_terminal() -> None:
    """Forever node reservations are released after workflow reaches terminal state."""
    wf = DynamicWorkflow(name="res_wf")
    wf.add_node("step1", handler=lambda _c: "ok")

    app, engine, plugin = _make_engine_and_app([wf])
    async with AsyncTestClient(app):
        run_id = await engine.start("res_wf")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        run, _ = await engine.snapshot(run_id)
        assert run.status == "completed"
        identity = await service.get_task_identity(f"wf-node:{run_id}:step1")
        assert identity is None


@pytest.mark.anyio
async def test_start_without_registering_engine_raises() -> None:
    """An engine that was never registered as a plugin refuses to start runs."""
    wf = DynamicWorkflow(name="no_plugin")
    wf.add_node("step1", handler=lambda _c: "ok")
    engine = DurableWorkflowEngine([wf], store=MemoryStore())

    with pytest.raises(ImproperlyConfiguredException, match="is not registered"):
        await engine.start("no_plugin")


def test_engine_without_queue_plugin_fails_at_app_init() -> None:
    """Registering the engine without QueuePlugin fails while building the app."""
    wf = DynamicWorkflow(name="no_queue")
    wf.add_node("step1", handler=lambda _c: "ok")

    with pytest.raises(ImproperlyConfiguredException, match="requires QueuePlugin"):
        Litestar(plugins=[DurableWorkflowEngine([wf])])


def test_engine_wiring_defaults_and_preserves_user_resolver() -> None:
    """App init chains the engine after a user resolver, resolves the app store, and provides the engine."""
    wf = DynamicWorkflow(name="wired")
    wf.add_node("step1", handler=lambda _c: "ok")

    async def user_resolver(_task: Any, _record: Any, _context: Any) -> dict[str, object]:
        return {"user_dep": 1}

    shared_store = MemoryStore()
    engine = DurableWorkflowEngine([wf])
    plugin = QueuePlugin(
        QueueConfig(
            queue_backend="memory", worker=WorkerConfig(placement="external"), task_dependency_resolver=user_resolver
        )
    )
    app = Litestar(plugins=[plugin, engine], stores={"litestar_mcp_workflows": shared_store})
    Litestar(plugins=[plugin, engine])

    resolver = plugin.config.task_dependency_resolver
    assert isinstance(resolver, TaskDependencyChain)
    assert resolver.resolvers == (user_resolver, engine.resolve_task_dependencies)
    assert engine.store.store is shared_store
    assert app.stores.get("litestar_mcp_workflows") is shared_store
    assert "workflow_engine" in app.dependencies


def test_engine_rejects_queue_task_dependency_provider() -> None:
    """A queue configured with task_dependency_provider cannot also take the engine's resolver."""
    wf = DynamicWorkflow(name="provider")
    wf.add_node("step1", handler=lambda _c: "ok")
    plugin = QueuePlugin(
        QueueConfig(
            queue_backend="memory",
            worker=WorkerConfig(placement="external"),
            task_dependency_provider=cast("Any", object()),
        )
    )

    with pytest.raises(ImproperlyConfiguredException, match="task_dependency_provider"):
        Litestar(plugins=[plugin, DurableWorkflowEngine([wf])])


def test_workflow_registry_validates_and_rejects_duplicates() -> None:
    """WorkflowRegistry validates DAGs and enforces unique workflow names."""
    wf1 = DynamicWorkflow(name="dup")
    wf1.add_node("n1", handler=lambda _c: 1)
    wf2 = DynamicWorkflow(name="dup")
    wf2.add_node("n1", handler=lambda _c: 2)

    with pytest.raises(ImproperlyConfiguredException, match="Duplicate workflow name"):
        WorkflowRegistry([wf1, wf2])

    registry = WorkflowRegistry([wf1])
    with pytest.raises(KeyError, match="Unknown workflow"):
        registry.get("nonexistent")


@pytest.mark.anyio
async def test_watchdog_reenqueues_stalled_advance() -> None:
    """A run whose advance was lost completes after a watchdog tick."""
    counter = {"a": 0, "b": 0}

    def _step_a(_c: WorkflowContext) -> str:
        counter["a"] += 1
        return "a_val"

    def _step_b(c: WorkflowContext) -> str:
        counter["b"] += 1
        return f"b_{c.node_outputs['a']}"

    wf = DynamicWorkflow(name="stalled_wf")
    wf.add_node("a", handler=_step_a)
    wf.add_node("b", handler=_step_b, depends_on=["a"])

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)
        run_id = await engine.start("stalled_wf")
        backend = service.get_queue_backend()
        await backend.cancel_tasks(queue="workflow")

        await engine.store.put_node(run_id, NodeRecord(node="a", status="completed", output="a_val"))
        await service.reset_task_identity(f"wf-node:{run_id}:a")

        status = await watch_workflow(run_id=run_id, tick=1, workflow_engine=engine)
        assert status == "running"

        await _drain(service, plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert counter["a"] == 0
        assert counter["b"] == 1
        assert ctx.node_outputs["b"] == "b_a_val"


@pytest.mark.anyio
async def test_watchdog_schedules_next_tick() -> None:
    """Watchdog schedules the next tick with run_after when run is still running."""
    counter = {"steps": 0}

    async def _long_step(_c: WorkflowContext) -> str:
        counter["steps"] += 1
        return "step_done"

    wf = DynamicWorkflow(name="long_wf")
    wf.add_node("step1", handler=_long_step)

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=60.0)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)
        run_id = await engine.start("long_wf")

        backend = service.get_queue_backend()
        tick1_task = await backend.get_task_by_key(f"wf-watchdog:{run_id}:1")
        assert tick1_task is not None
        assert tick1_task.scheduled_at is not None
        now = datetime.now(timezone.utc)
        diff1 = abs((tick1_task.scheduled_at - (now + timedelta(seconds=60))).total_seconds())
        assert diff1 < 5.0

        status = await watch_workflow(run_id=run_id, tick=1, workflow_engine=engine)
        assert status == "running"

        tick2_task = await backend.get_task_by_key(f"wf-watchdog:{run_id}:2")
        assert tick2_task is not None
        assert tick2_task.scheduled_at is not None
        diff2 = abs((tick2_task.scheduled_at - (now + timedelta(seconds=60))).total_seconds())
        assert diff2 < 5.0


@pytest.mark.anyio
async def test_watchdog_stops_on_terminal_run() -> None:
    """Watchdog tick returns terminal status and does not enqueue another tick."""
    wf = DynamicWorkflow(name="quick_wf")
    wf.add_node("n1", handler=lambda _c: "quick")

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=30.0)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)
        run_id = await engine.start("quick_wf")
        await _drain(service, plugin.config.worker, engine, run_id)

        run, _ = await engine.snapshot(run_id)
        assert run.status == "completed"

        assert await watch_workflow(run_id="nonexistent", tick=1, workflow_engine=engine) is None

        tick_result = await watch_workflow(run_id=run_id, tick=2, workflow_engine=engine)
        assert tick_result == "completed"

        backend = service.get_queue_backend()
        tick3_task = await backend.get_task_by_key(f"wf-watchdog:{run_id}:3")
        assert tick3_task is None


@pytest.mark.anyio
async def test_watchdog_times_out_old_run() -> None:
    """Watchdog marks runs older than run_timeout_seconds as failed and releases reservations."""
    wf = DynamicWorkflow(name="timeout_wf")
    wf.add_node("slow_node", handler=lambda _c: "ok")

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=30.0, run_timeout_seconds=0.01)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)
        run_id = await engine.start("timeout_wf")
        await anyio.sleep(0.02)

        status = await watch_workflow(run_id=run_id, tick=1, workflow_engine=engine)
        assert status == "failed"

        run, _ = await engine.snapshot(run_id)
        assert run.status == "failed"
        assert run.error == "workflow timed out"

        identity = await service.get_task_identity(f"wf-node:{run_id}:slow_node")
        assert identity is None


@pytest.mark.anyio
async def test_watchdog_immediate_backend_behavior() -> None:
    """Immediate backend rejects start when watchdog is enabled, but succeeds when disabled."""
    wf = DynamicWorkflow(name="imm_wf")
    wf.add_node("step1", handler=lambda _c: "done")

    app_rejected, engine_rejected, _ = _make_engine_and_app(
        [wf],
        watchdog_interval=30.0,
        execution_backend="immediate",
    )
    async with AsyncTestClient(app_rejected):
        with pytest.raises(ImproperlyConfiguredException, match="watchdog requires a non-immediate execution backend"):
            await engine_rejected.start("imm_wf")

    app_allowed, engine_allowed, _ = _make_engine_and_app(
        [wf],
        watchdog_interval=None,
        execution_backend="immediate",
    )
    async with AsyncTestClient(app_allowed):
        run_id = await engine_allowed.start("imm_wf")
        assert run_id is not None
        run, ctx = await engine_allowed.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs["step1"] == "done"


@pytest.mark.anyio
async def test_standalone_worker_lifespan_runs_workflow() -> None:
    """A standalone worker resolves the engine's queue service from the worker-bound app state."""
    wf = DynamicWorkflow(name="standalone")
    wf.add_node("a", handler=lambda _c: {"v": 1})
    wf.add_node("b", handler=lambda c: {"v": c.node_outputs["a"]["v"] + 1}, depends_on=["a"])
    app, engine, plugin = _make_engine_and_app([wf])

    async with plugin.open_worker_service(app) as service:
        await service.open()
        try:
            run_id = await engine.start("standalone")
            await _drain(service, plugin.config.worker, engine, run_id)
            run, ctx = await engine.snapshot(run_id)
        finally:
            await service.close()

    assert run.status == "completed"
    assert ctx.node_outputs["b"] == {"v": 2}


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"run_timeout_seconds": 0.0}, "run_timeout_seconds"),
        ({"run_timeout_seconds": -1.0}, "run_timeout_seconds"),
        ({"run_timeout_seconds": float("nan")}, "run_timeout_seconds"),
        ({"run_timeout_seconds": float("inf")}, "run_timeout_seconds"),
        ({"run_timeout_seconds": True}, "run_timeout_seconds"),
        ({"watchdog_interval": 0.0}, "watchdog_interval"),
        ({"watchdog_interval": -5.0}, "watchdog_interval"),
        ({"watchdog_interval": float("nan")}, "watchdog_interval"),
        ({"watchdog_interval": False}, "watchdog_interval"),
        ({"store_ttl_seconds": 0}, "store_ttl_seconds"),
        ({"store_ttl_seconds": -10}, "store_ttl_seconds"),
        ({"store_ttl_seconds": True}, "store_ttl_seconds"),
    ],
)
def test_durable_workflow_engine_validates_timing_and_ttl(kwargs: dict[str, Any], match: str) -> None:
    """DurableWorkflowEngine rejects non-positive, non-finite, or boolean timeout and TTL values."""
    wf = DynamicWorkflow(name="wf")
    wf.add_node("n1", handler=lambda _c: 1)
    with pytest.raises(ValueError, match=match):
        DurableWorkflowEngine([wf], **kwargs)


def test_durable_workflow_engine_computes_and_propagates_store_ttl() -> None:
    """DurableWorkflowEngine sizes store TTL past run_timeout_seconds and honors explicit overrides."""
    wf = DynamicWorkflow(name="wf")
    wf.add_node("n1", handler=lambda _c: 1)
    default_engine = DurableWorkflowEngine(
        [wf], store=MemoryStore(), run_timeout_seconds=100_000.0, watchdog_interval=60.0
    )
    assert default_engine.store.ttl_seconds == 103_600

    explicit_engine = DurableWorkflowEngine([wf], store=MemoryStore(), store_ttl_seconds=5000)
    assert explicit_engine.store.ttl_seconds == 5000


@pytest.mark.anyio
async def test_durable_workflow_execute_node_skips_terminated_run() -> None:
    """execute_node returns early without running handler when the run is already terminal."""
    ran = False

    def _handler(_c: WorkflowContext) -> str:
        nonlocal ran
        ran = True
        return "should-not-run"

    wf = DynamicWorkflow(name="term_wf")
    wf.add_node("step1", handler=_handler)
    app, engine, _plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        run_id = await engine.start("term_wf")
        await engine.store.set_run_status(run_id, "failed", error="timed out")
        await engine.execute_node(run_id, "step1")
        assert ran is False
        assert await engine.store.get_node(run_id, "step1") is None


@pytest.mark.anyio
async def test_workflow_store_interrupts_attempts_and_monotonic_cancelled() -> None:
    """WorkflowStore persists interrupts, attempt diagnostics, TTLs, and monotonic cancelled runs."""
    recording_store = RecordingStore()
    wf_store = WorkflowStore(store=recording_store, ttl_seconds=900)

    run = WorkflowRun(run_id="run-hitl", workflow="pipeline", state={"env": "staging"})
    await wf_store.create_run(run)

    interrupt = WorkflowInterrupt(
        interrupt_id="intr-1",
        node="approve",
        message="Approve deployment?",
        payload={"version": "1.2.3"},
        rerun_on_resume=True,
        response_schema_name="ApprovalResponse",
    )
    await wf_store.put_interrupt("run-hitl", interrupt)
    loaded_interrupt = await wf_store.get_interrupt("run-hitl", "intr-1")
    assert loaded_interrupt is not None
    assert loaded_interrupt.node == "approve"
    assert loaded_interrupt.payload == {"version": "1.2.3"}
    assert loaded_interrupt.rerun_on_resume is True
    assert loaded_interrupt.response_schema_name == "ApprovalResponse"

    interrupts = await wf_store.get_interrupts("run-hitl", ["intr-1", "missing"])
    assert set(interrupts.keys()) == {"intr-1"}

    attempt_rec = NodeRecord(node="flaky", status="failed", error="RuntimeError: transient", attempt=1)
    await wf_store.put_attempt("run-hitl", attempt_rec)
    loaded_attempt = await wf_store.get_attempt("run-hitl", "flaky", 1)
    assert loaded_attempt is not None
    assert loaded_attempt.attempt == 1
    assert loaded_attempt.error == "RuntimeError: transient"

    await wf_store.put_node("run-hitl", NodeRecord(node="flaky", status="retrying", attempt=2, next_retry_at=100.0))
    await wf_store.put_node("run-hitl", NodeRecord(node="done", status="completed", output="ok"))
    paused_run = await wf_store.set_run_status(
        "run-hitl",
        "paused",
        pending_interrupts=["intr-1"],
        resume_inputs={"intr-0": "prev"},
    )
    assert paused_run.status == "paused"
    assert paused_run.pending_interrupts == ["intr-1"]

    nodes = await wf_store.get_nodes("run-hitl", ["flaky", "done"])
    ctx = wf_store.to_context(paused_run, nodes)
    assert ctx.status == "paused"
    assert ctx.resume_inputs == {"intr-0": "prev"}
    assert "done" in ctx.step_results
    assert "flaky" not in ctx.step_results

    resumed_run = await wf_store.set_run_status("run-hitl", "running", pending_interrupts=[])
    assert resumed_run.status == "running"

    cancelled_run = await wf_store.set_run_status("run-hitl", "cancelled", cancel_reason="operator stop")
    assert cancelled_run.status == "cancelled"
    assert cancelled_run.cancel_reason == "operator stop"

    after_cancel = await wf_store.set_run_status("run-hitl", "completed")
    assert after_cancel.status == "cancelled"
    assert after_cancel.cancel_reason == "operator stop"

    await wf_store.clear_node("run-hitl", "done")
    assert await wf_store.get_node("run-hitl", "done") is None

    await wf_store.delete_interrupt("run-hitl", "intr-1")
    assert await wf_store.get_interrupt("run-hitl", "intr-1") is None

    assert len(recording_store.set_calls) >= 7
    assert all(expires_in == 900 for _, expires_in in recording_store.set_calls)


@pytest.mark.anyio
@pytest.mark.parametrize("rerun_on_resume", [True, False])
async def test_durable_workflow_request_input_pause_and_resume(rerun_on_resume: bool) -> None:
    """RequestInput pauses durable workflow execution and resumes with or without re-running the node."""
    calls = {"prepare": 0, "gate": 0, "finalize": 0}

    def _prepare(_c: WorkflowContext) -> str:
        calls["prepare"] += 1
        return "prepared"

    def _gate(c: WorkflowContext) -> str:
        calls["gate"] += 1
        if "gate-1" not in c.resume_inputs:
            exc = RequestInput(
                "Approve deployment?",
                interrupt_id="gate-1",
                payload={"step": "gate"},
                rerun_on_resume=rerun_on_resume,
            )
            raise exc
        return f"rerun:{c.resume_inputs['gate-1']}"

    def _finalize(c: WorkflowContext) -> str:
        calls["finalize"] += 1
        return f"{c.node_outputs['prepare']}->{c.node_outputs['gate']}"

    wf = DynamicWorkflow(name="hitl_wf")
    wf.add_node("prepare", handler=_prepare)
    wf.add_node("gate", handler=_gate, depends_on=["prepare"])
    wf.add_node("finalize", handler=_finalize, depends_on=["gate"])

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=30.0)
    async with AsyncTestClient(app):
        run_id = await engine.start("hitl_wf")
        service = plugin.config.get_service(app.state)
        await _drain(service, plugin.config.worker, engine, run_id)

        paused_run, paused_ctx = await engine.snapshot(run_id)
        assert paused_run.status == "paused"
        assert paused_run.pending_interrupts == ["gate-1"]
        assert paused_ctx.status == "paused"

        stored_interrupt = await engine.store.get_interrupt(run_id, "gate-1")
        assert stored_interrupt is not None
        assert stored_interrupt.message == "Approve deployment?"
        assert stored_interrupt.rerun_on_resume is rerun_on_resume

        watch_status = await watch_workflow(run_id=run_id, tick=2, workflow_engine=engine)
        assert watch_status == "paused"
        backend = service.get_queue_backend()
        assert await backend.get_task_by_key(f"wf-watchdog:{run_id}:3") is None

        resumed_status = await engine.resume(run_id, inputs={"gate": "yes"})
        assert resumed_status == "running"
        await _drain(service, plugin.config.worker, engine, run_id)

        final_run, final_ctx = await engine.snapshot(run_id)
        assert final_run.status == "completed"
        expected_gate = "rerun:yes" if rerun_on_resume else "yes"
        assert final_ctx.node_outputs["gate"] == expected_gate
        assert final_ctx.node_outputs["finalize"] == f"prepared->{expected_gate}"
        assert calls["prepare"] == 1
        assert calls["gate"] == (2 if rerun_on_resume else 1)
        assert calls["finalize"] == 1
        assert await engine.store.get_interrupt(run_id, "gate-1") is None
        assert await service.get_task_identity(f"wf-node:{run_id}:gate") is None


@pytest.mark.anyio
@pytest.mark.parametrize("pause_first", [False, True])
async def test_durable_workflow_cancel_stops_pending_nodes(pause_first: bool) -> None:
    """cancel() transitions running or paused workflows to cancelled and blocks pending node execution."""
    executed: list[str] = []

    def _step1(_c: WorkflowContext) -> str:
        executed.append("step1")
        if pause_first:
            exc = RequestInput("Hold", interrupt_id="hold-1")
            raise exc
        return "one"

    def _step2(_c: WorkflowContext) -> str:
        executed.append("step2")
        return "two"

    wf = DynamicWorkflow(name="cancel_wf")
    wf.add_node("step1", handler=_step1)
    wf.add_node("step2", handler=_step2, depends_on=["step1"])

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=30.0)
    async with AsyncTestClient(app):
        run_id = await engine.start("cancel_wf")
        service = plugin.config.get_service(app.state)
        if pause_first:
            await _drain(service, plugin.config.worker, engine, run_id)

        cancel_status = await engine.cancel(run_id, reason="operator stop")
        assert cancel_status == "cancelled"
        await _drain_worker_steps(service, plugin.config.worker, steps=8)

        run, _ctx = await engine.snapshot(run_id)
        assert run.status == "cancelled"
        assert run.cancel_reason == "operator stop"
        assert "step2" not in executed
        if not pause_first:
            assert "step1" not in executed
        assert await service.get_task_identity(f"wf-node:{run_id}:step1") is None
        assert await service.get_task_identity(f"wf-node:{run_id}:step2") is None
        assert await engine.cancel(run_id, reason="ignored") == "cancelled"
        with pytest.raises(KeyError):
            await engine.cancel("nonexistent-run")


@pytest.mark.anyio
@pytest.mark.parametrize(("fail_count", "expected_status"), [(2, "completed"), (3, "failed")])
async def test_durable_workflow_attempt_scoped_node_retries(fail_count: int, expected_status: str) -> None:
    """RetryConfig retries with attempt-scoped keys without resetting attempt 1 identity mid-retry."""
    counts = {"flaky": 0, "healthy": 0, "after": 0}

    def _flaky(_c: WorkflowContext) -> str:
        counts["flaky"] += 1
        if counts["flaky"] <= fail_count:
            msg = f"boom #{counts['flaky']}"
            raise RuntimeError(msg)
        return "recovered"

    def _healthy(_c: WorkflowContext) -> str:
        counts["healthy"] += 1
        return "steady"

    def _after(c: WorkflowContext) -> str:
        counts["after"] += 1
        return f"{c.node_outputs['flaky']}+{c.node_outputs['healthy']}"

    wf = DynamicWorkflow(name="retry_wf")
    wf.add_node(
        WorkflowNode(
            name="flaky",
            handler=_flaky,
            retry=RetryConfig(max_attempts=3, initial_delay=0.0),
        )
    )
    wf.add_node("healthy", handler=_healthy)
    wf.add_node("after", handler=_after, depends_on=["flaky", "healthy"])

    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        run_id = await engine.start("retry_wf")
        service = plugin.config.get_service(app.state)
        await _drain_worker_steps(service, plugin.config.worker, steps=3)

        mid_flaky = await engine.store.get_node(run_id, "flaky")
        assert mid_flaky is not None
        assert mid_flaky.status == "retrying"
        assert await service.get_task_identity(f"wf-node:{run_id}:flaky") is not None
        await engine.advance(run_id)
        assert counts["flaky"] == 1

        await _drain(service, plugin.config.worker, engine, run_id)

        run, ctx = await engine.snapshot(run_id)
        assert run.status == expected_status
        assert counts["healthy"] == 1
        attempt1 = await engine.store.get_attempt(run_id, "flaky", 1)
        attempt2 = await engine.store.get_attempt(run_id, "flaky", 2)
        assert attempt1 is not None
        assert attempt1.status == "failed"
        assert attempt2 is not None
        assert attempt2.status == "failed"

        flaky_rec = await engine.store.get_node(run_id, "flaky")
        assert flaky_rec is not None
        assert flaky_rec.attempt == 3
        assert flaky_rec.status == ("completed" if expected_status == "completed" else "failed")
        if expected_status == "completed":
            assert ctx.node_outputs["after"] == "recovered+steady"
            assert counts["after"] == 1
        else:
            assert ctx.step_results["after"].status == "skipped"
            assert counts["after"] == 0

        await _assert_identities_absent(
            service,
            (
                f"wf-node:{run_id}:flaky",
                f"wf-node:{run_id}:flaky:a2",
                f"wf-node:{run_id}:flaky:a3",
                f"wf-node:{run_id}:healthy",
                f"wf-node:{run_id}:after",
            ),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("persisted_dict_route", [False, True])
async def test_durable_workflow_routed_decision_and_response_schema_resume(persisted_dict_route: bool) -> None:
    """advance() routes diamond-merge RouteDecision outputs and resume() validates response_schema."""

    class ApprovalInput(msgspec.Struct):
        approved: bool

    routed_wf = DynamicWorkflow(name="routed_wf")
    routed_wf.add_node("router", handler=lambda _c: RouteDecision(routes=("fast",), output="fast-ok"))
    routed_wf.add_node("fast_branch", handler=lambda c: f"ran:{c.node_outputs['router']}")
    routed_wf.add_node("slow_branch", handler=lambda _c: "should-skip")
    routed_wf.add_node(JoinNode(name="join", depends_on=["fast_branch", "slow_branch"]))
    routed_wf.add_routes("router", {"fast": "fast_branch", "slow": "slow_branch"})

    gate_calls = {"count": 0}

    def _schema_gate(c: WorkflowContext) -> str:
        gate_calls["count"] += 1
        if "schema-1" not in c.resume_inputs:
            exc = RequestInput(
                "Need approval",
                interrupt_id="schema-1",
                response_schema=ApprovalInput,
                rerun_on_resume=True,
            )
            raise exc
        val = c.resume_inputs["schema-1"]
        approved = val.approved if isinstance(val, ApprovalInput) else bool(val["approved"])
        return "ok" if approved else "denied"

    schema_wf = DynamicWorkflow(name="schema_wf")
    schema_wf.add_node("gate", handler=_schema_gate)

    app, engine, plugin = _make_engine_and_app([routed_wf, schema_wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)

        if persisted_dict_route:
            routed_run_id = "dict-route-run"
            await engine.store.create_run(WorkflowRun(run_id=routed_run_id, workflow="routed_wf"))
            await engine.store.put_node(
                routed_run_id,
                NodeRecord(node="router", status="completed", output={"routes": ["fast"], "output": "dict-ok"}),
            )
            await engine.advance(routed_run_id)
        else:
            routed_run_id = await engine.start("routed_wf")

        await _drain(service, plugin.config.worker, engine, routed_run_id)
        routed_run, routed_ctx = await engine.snapshot(routed_run_id)
        assert routed_run.status == "completed"
        assert routed_ctx.step_results["slow_branch"].status == "skipped"
        expected_branch = "ran:{'routes': ['fast'], 'output': 'dict-ok'}" if persisted_dict_route else "ran:fast-ok"
        assert routed_ctx.node_outputs["join"] == {"fast_branch": expected_branch}

        schema_run_id = await engine.start("schema_wf")
        await _drain(service, plugin.config.worker, engine, schema_run_id)
        with pytest.raises(ValueError, match="response_schema validation"):
            await engine.resume(schema_run_id, inputs={"gate": {"approved": "invalid"}})

        engine._interrupt_schemas.clear()
        engine.register(schema_wf, response_schemas={ApprovalInput.__qualname__: ApprovalInput})
        await engine.resume(schema_run_id, inputs={"gate": {"approved": True}})
        await _drain(service, plugin.config.worker, engine, schema_run_id)

        done_run, done_ctx = await engine.snapshot(schema_run_id)
        assert done_run.status == "completed"
        assert done_ctx.node_outputs["gate"] == "ok"
        assert gate_calls["count"] == 2
        assert await service.get_task_identity(f"wf-node:{schema_run_id}:gate") is None
        with pytest.raises(ValueError, match="Cannot resume"):
            await engine.resume(schema_run_id, inputs={})


@pytest.mark.anyio
@pytest.mark.parametrize("retry", [False, True])
async def test_resume_requeues_attempt_consumed_while_paused(retry: bool) -> None:
    """Only the attempt consumed while paused needs a new reservation."""
    calls: list[str] = []

    def _work(_ctx: WorkflowContext) -> str:
        calls.append("work")
        if retry and len(calls) == 1:
            raise TimeoutError
        return "done"

    def _approve(_ctx: WorkflowContext) -> str:
        msg = "Approve?"
        raise RequestInput(msg, interrupt_id="approval")

    wf = DynamicWorkflow(name="paused_attempt")
    work = WorkflowNode(name="work", handler=_work, retry=RetryConfig(max_attempts=2, initial_delay=0.0))
    if retry:
        wf.add_node(work)
    wf.add_node("approve", handler=_approve)
    if not retry:
        wf.add_node(work)
    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        service = plugin.config.get_service(app.state)
        run_id = await engine.start(wf.name)
        await _drain_worker_steps(service, plugin.config.worker, steps=5)
        run, _ = await engine.snapshot(run_id)
        assert run.status == "paused"
        assert len(calls) == int(retry)
        if retry:
            assert await service.get_task_identity(f"wf-node:{run_id}:work") is not None
        await engine.resume(run_id, {"approval": True})
        await _drain(service, plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs["work"] == "done"
        record = await engine.store.get_node(run_id, "work")
        assert record is not None and record.attempt == len(calls) == 1 + int(retry)


@pytest.mark.anyio
async def test_concurrent_interrupts_survive_stale_run_status() -> None:
    """Paused nodes remain discoverable after a competing run update."""
    both_started = anyio.Event()

    async def _first(_ctx: WorkflowContext) -> str:
        await both_started.wait()
        msg = "First?"
        raise RequestInput(msg, interrupt_id="one")

    async def _second(_ctx: WorkflowContext) -> str:
        both_started.set()
        msg = "Second?"
        raise RequestInput(msg, interrupt_id="two")

    wf = DynamicWorkflow(name="parallel_input")
    wf.add_node("first", handler=_first)
    wf.add_node("second", handler=_second)
    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        run_id = await engine.start(wf.name)
        async with anyio.create_task_group() as group:
            group.start_soon(engine.execute_node, run_id, "first")
            group.start_soon(engine.execute_node, run_id, "second")
        await engine.store.set_run_status(run_id, "paused", pending_interrupts=["two"])
        run, _ = await engine.snapshot(run_id)
        assert set(run.pending_interrupts) == {"one", "two"}
        assert await engine.resume(run_id, {"one": 1}) == "paused"
        assert await engine.resume(run_id, {"two": 2}) == "running"
        await _drain(plugin.config.get_service(app.state), plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs == {"first": 1, "second": 2}


@pytest.mark.anyio
async def test_resume_scopes_schemas_and_rejects_missing_interrupts() -> None:
    """Reusing an interrupt ID in another run must not change the expected type."""

    def _ask(ctx: WorkflowContext) -> str:
        msg = "Value?"
        raise RequestInput(msg, interrupt_id="value", response_schema=int if ctx.state["number"] else str)

    wf = DynamicWorkflow(name="typed")
    wf.add_node("ask", handler=_ask)
    app, engine, _ = _make_engine_and_app([wf], watchdog_interval=None, execution_backend="immediate")
    async with AsyncTestClient(app):
        first = await engine.start(wf.name, {"number": True})
        second = await engine.start(wf.name, {"number": False})
        with pytest.raises(ValueError, match="response_schema validation"):
            await engine.resume(first, {"value": "no"})
        assert await engine.resume(first, {"value": 1}) == "completed"
        engine._interrupt_schemas.clear()
        with pytest.raises(ValueError, match="Unknown response_schema"):
            await engine.resume(second, {"value": "yes"})
        await engine.store.delete_interrupt(second, "value")
        with pytest.raises(ValueError, match="Missing pending interrupts"):
            await engine.resume(second, {"value": "yes"})
        run, _ = await engine.snapshot(second)
        assert run.status == "paused"


@pytest.mark.anyio
@pytest.mark.parametrize("failed_key", [":node:ask", ":run"])
async def test_resume_retries_failed_resolution_write(failed_key: str) -> None:
    """Retrying a failed store write retains both the interrupt and its response."""

    class UnavailableStore(MemoryStore):
        unavailable = False
        writes = 0

        async def set(self, key: str, value: str | bytes, expires_in: int | timedelta | None = None) -> None:
            if self.unavailable and key.endswith(failed_key):
                self.writes += 1
                if failed_key != ":run" or self.writes == 2:
                    raise OSError
            await super().set(key, value, expires_in=expires_in)

    def _ask(_ctx: WorkflowContext) -> str:
        msg = "Approve?"
        raise RequestInput(msg, interrupt_id="approval")

    wf = DynamicWorkflow(name="recover")
    wf.add_node("ask", handler=_ask)
    store = UnavailableStore()
    engine = DurableWorkflowEngine([wf], store=store, watchdog_interval=None)
    plugin = QueuePlugin(
        QueueConfig(queue_backend="memory", execution_backend="immediate", worker=WorkerConfig(placement="external"))
    )
    async with AsyncTestClient(Litestar(plugins=[plugin, engine])):
        run_id = await engine.start(wf.name)
        store.unavailable = True
        with pytest.raises(OSError):
            await engine.resume(run_id, {"approval": True})
        assert await engine.store.get_interrupt(run_id, "approval") is not None
        store.unavailable = False
        run, _ = await engine.snapshot(run_id)
        assert run.resume_inputs["approval"] is True
        assert await engine.resume(run_id) == "completed"
        _, ctx = await engine.snapshot(run_id)
        assert ctx.resume_inputs["approval"] is ctx.node_outputs["ask"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("failed", [False, True])
async def test_join_uses_declared_and_explicit_predecessors(failed: bool) -> None:
    """A successful explicit edge activates a join despite a skipped or tolerated failed dependency."""

    def _fail(_ctx: WorkflowContext) -> str:
        raise TimeoutError

    wf = DynamicWorkflow(name="mixed")
    wf.add_node("optional", handler=_fail, condition=lambda _ctx: failed)
    wf.add_node("other", handler=lambda _ctx: "done")
    wf.add_node(JoinNode(name="join", depends_on=["optional"], allow_failed=True))
    wf.add_edge("other", "join")
    app, engine, plugin = _make_engine_and_app([wf], watchdog_interval=None)
    async with AsyncTestClient(app):
        run_id = await engine.start(wf.name)
        await _drain(plugin.config.get_service(app.state), plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs["join"] == {"other": "done"}


@pytest.mark.anyio
async def test_late_interrupt_does_not_restore_resolved_sibling() -> None:
    """A sibling that finishes pausing after resume must publish only outstanding requests."""
    started = anyio.Event()
    request = anyio.Event()
    writing = anyio.Event()
    release = anyio.Event()

    class DelayedStore(MemoryStore):
        async def set(self, key: str, value: str | bytes, expires_in: int | timedelta | None = None) -> None:
            if key.endswith(":node:late"):
                writing.set()
                await release.wait()
            await super().set(key, value, expires_in=expires_in)

    def _first(_ctx: WorkflowContext) -> str:
        msg = "First?"
        raise RequestInput(msg, interrupt_id="first-input")

    async def _late(_ctx: WorkflowContext) -> str:
        started.set()
        await request.wait()
        msg = "Second?"
        raise RequestInput(msg, interrupt_id="late-input")

    wf = DynamicWorkflow(name="late_request")
    wf.add_node("first", handler=_first)
    wf.add_node("late", handler=_late)
    engine = DurableWorkflowEngine([wf], store=DelayedStore(), watchdog_interval=None)
    plugin = QueuePlugin(QueueConfig(queue_backend="memory", worker=WorkerConfig(placement="external")))
    async with AsyncTestClient(Litestar(plugins=[plugin, engine])) as client:
        run_id = await engine.start(wf.name)
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(engine.execute_node, run_id, "late")
                await started.wait()
                await engine.execute_node(run_id, "first")
                request.set()
                await writing.wait()
                assert await engine.resume(run_id, {"first-input": "a"}) == "running"
                release.set()
        run, _ = await engine.snapshot(run_id)
        assert run.pending_interrupts == ["late-input"]
        await engine.resume(run_id, {"late-input": "b"})
        await _drain(plugin.config.get_service(client.app.state), plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs == {"first": "a", "late": "b"}


@pytest.mark.anyio
async def test_delayed_run_write_cannot_restore_resolved_interrupt() -> None:
    """Stale run metadata must not override an already committed node result."""
    writing = anyio.Event()
    release = anyio.Event()

    class DelayedStore(MemoryStore):
        delay = False

        async def set(self, key: str, value: str | bytes, expires_in: int | timedelta | None = None) -> None:
            if self.delay and key.endswith(":run"):
                self.delay = False
                writing.set()
                await release.wait()
            await super().set(key, value, expires_in=expires_in)

    wf = DynamicWorkflow(name="delayed_run")
    wf.add_node("first", handler=lambda _ctx: None)
    wf.add_node("second", handler=lambda _ctx: None)
    store = DelayedStore()
    engine = DurableWorkflowEngine([wf], store=store, watchdog_interval=None)
    plugin = QueuePlugin(QueueConfig(queue_backend="memory", worker=WorkerConfig(placement="external")))
    async with AsyncTestClient(Litestar(plugins=[plugin, engine])) as client:
        run_id = await engine.start(wf.name)
        await engine.store.put_interrupt(run_id, WorkflowInterrupt(node="first", interrupt_id="one"))
        await engine.store.put_interrupt(run_id, WorkflowInterrupt(node="second", interrupt_id="two"))
        await engine.store.put_node(run_id, NodeRecord(node="first", status="paused", interrupt_id="one"))
        await engine.store.put_node(run_id, NodeRecord(node="second", status="paused", interrupt_id="two"))

        async def _write_snapshot() -> None:
            run, _ = await engine.snapshot(run_id)
            assert run.pending_interrupts == ["one", "two"]
            await engine.store.set_run_status(run_id, "paused", pending_interrupts=run.pending_interrupts)

        store.delay = True
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(_write_snapshot)
                await writing.wait()
                assert await engine.resume(run_id, {"one": 1}) == "paused"
                assert await engine.store.get_interrupt(run_id, "one") is None
                release.set()
        run = await engine.store.get_run(run_id)
        assert run is not None and run.pending_interrupts == ["two"]
        await engine.resume(run_id, {"two": 2})
        await _drain(plugin.config.get_service(client.app.state), plugin.config.worker, engine, run_id)
        run, ctx = await engine.snapshot(run_id)
        assert run.status == "completed"
        assert ctx.node_outputs == {"first": 1, "second": 2}


@pytest.mark.anyio
async def test_resume_advances_when_interrupt_cleanup_fails() -> None:
    """A delete failure leaves a TTL-bound record without blocking downstream nodes."""

    class UnavailableStore(MemoryStore):
        async def delete(self, key: str) -> None:
            if key.endswith(":interrupt:approval"):
                raise OSError
            await super().delete(key)

    def _ask(_ctx: WorkflowContext) -> str:
        msg = "Approve?"
        raise RequestInput(msg, interrupt_id="approval")

    wf = DynamicWorkflow(name="cleanup")
    wf.add_node("ask", handler=_ask)
    wf.add_node("after", handler=lambda ctx: ctx.node_outputs["ask"], depends_on=["ask"])
    engine = DurableWorkflowEngine([wf], store=UnavailableStore(), watchdog_interval=None)
    plugin = QueuePlugin(
        QueueConfig(queue_backend="memory", execution_backend="immediate", worker=WorkerConfig(placement="external"))
    )
    async with AsyncTestClient(Litestar(plugins=[plugin, engine])):
        run_id = await engine.start(wf.name)
        assert await engine.resume(run_id, {"approval": True}) == "completed"
        assert await engine.store.get_interrupt(run_id, "approval") is not None
        run, ctx = await engine.snapshot(run_id)
        assert not run.pending_interrupts
        assert ctx.node_outputs["after"] is True


@pytest.mark.anyio
async def test_resume_distinguishes_schemas_with_the_same_class_name() -> None:
    """A restarted worker must resolve a qualified name and reject ambiguous short names."""
    billing = msgspec.defstruct("Answer", [("amount", int)], module="billing")
    shipping = msgspec.defstruct("Answer", [("address", str)], module="shipping")

    def _ask(_ctx: WorkflowContext) -> str:
        msg = "Address?"
        raise RequestInput(msg, interrupt_id="value", response_schema=shipping)

    wf = DynamicWorkflow(name="schemas")
    wf.add_node("ask", handler=_ask)
    app, engine, _ = _make_engine_and_app([wf], watchdog_interval=None, execution_backend="immediate")
    async with AsyncTestClient(app):
        run_id = await engine.start(wf.name)
        interrupt = await engine.store.get_interrupt(run_id, "value")
        assert interrupt is not None and interrupt.response_schema_name == "shipping.Answer"
        engine._interrupt_schemas.clear()
        engine.register(wf, response_schemas={"bill": billing, "ship": shipping})
        with pytest.raises(ValueError, match="response_schema validation"):
            await engine.resume(run_id, {"value": {"amount": 3}})
        interrupt.response_schema_name = "Answer"
        await engine.store.put_interrupt(run_id, interrupt)
        with pytest.raises(ValueError, match="Ambiguous response_schema"):
            await engine.resume(run_id, {"value": {"amount": 3}})
        interrupt.response_schema_name = "shipping.Answer"
        await engine.store.put_interrupt(run_id, interrupt)
        assert await engine.resume(run_id, {"value": {"address": "Main"}}) == "completed"

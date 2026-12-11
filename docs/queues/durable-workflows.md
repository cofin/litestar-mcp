---
title: Durable DAG Workflows
---

# Durable Workflows

Chain Python functions and agent turns into multi-step pipelines that survive worker restarts. Define a `DynamicWorkflow` once and run it either in process or across `litestar-queues` workers with `DurableWorkflowEngine`.

```python title="durable_workflow.py"
--8<-- "docs/examples/snippets/durable_workflow.py:example"
```

Registering `DurableWorkflowEngine` injects `workflow_engine` into your route handlers automatically. It also attaches its queue dependencies to `QueuePlugin` without interfering with `QueueTaskExecutor`.

---

## Execution Model

The diagram below shows how the engine schedules ready nodes, checkpoints outputs, and uses a watchdog to recover stalled runs.

--8<-- "tools/docs/includes/diagram-durable-workflows.html"

---

## Defining Nodes

Add nodes to a `DynamicWorkflow` with `add_node`. At startup, the engine checks that every dependency exists and that the graph has no cycles.

| Option | Default | Role |
| :--- | :--- | :--- |
| `name` | Required | Unique identifier for the node within the workflow |
| `handler` | None | Sync or async Python callable receiving a workflow context and returning JSON-serializable data |
| `agent` | None | Agent instance executed as a turn when the node runs |
| `depends_on` | Empty | Upstream node names that must finish before this node becomes ready |
| `prompt` | None | Callable that builds the prompt string for an agent node from workflow context |
| `timeout_seconds` | 300.0 | Maximum runtime in seconds before the node times out |
| `condition` | None | Predicate checked before execution; returning false marks the node skipped |

If any upstream node in `depends_on` fails or is skipped, downstream nodes are marked skipped automatically.

---

## In-Process vs Distributed

You can execute the same `DynamicWorkflow` locally during tests or in single-process apps with `WorkflowEngine`:

```python title="local_workflow.py"
from litestar_mcp.agent.workflow import DynamicWorkflow, WorkflowContext, WorkflowEngine


async def fetch_items(ctx: WorkflowContext) -> list[str]:
    """Return initial items from workflow state."""
    return list(ctx.state.get("items", []))


async def count_items(ctx: WorkflowContext) -> int:
    """Count items produced by the fetch node."""
    return len(ctx.node_outputs["fetch"])


pipeline = DynamicWorkflow(name="local_pipeline")
pipeline.add_node("fetch", handler=fetch_items)
pipeline.add_node("count", handler=count_items, depends_on=["fetch"])


async def run_local() -> int:
    """Execute the workflow in process and return the final count."""
    engine = WorkflowEngine()
    ctx = await engine.execute_run(pipeline, initial_state={"items": ["a", "b", "c"]})
    return int(ctx.node_outputs["count"])
```

Switch to `DurableWorkflowEngine` when runs span multiple replicas or need crash recovery. Configure `queue` (default `"workflow"`), `watchdog_interval` (default 30 seconds), `run_timeout_seconds` (default 24 hours), or a custom `runtime_factory` on the plugin constructor.

---

## Checkpoints and Recovery

Each workflow run keeps its run metadata separate from individual node results in your shared store. Parallel branches write their own write-once node records, so concurrent workers never overwrite each other's outputs.

Call `await workflow_engine.snapshot(run_id)` from any replica to read the current run status and completed node outputs.

!!! note "Node Outputs Must Be JSON-Serializable"
    Every node handler must return JSON-serializable values. If encoding fails, the engine records that node as failed so the workflow stops predictably instead of hanging.

When two upstream branches finish around the same time, the queue backend deduplicates node scheduling so each node executes at most once per run.

If a broker hiccup or worker crash drops a follow-up advance job, a per-run delayed watchdog re-checks the workflow on each `watchdog_interval` tick. It schedules any unstarted ready nodes and fails the run if `run_timeout_seconds` has elapsed.

Delayed watchdog ticks require an asynchronous queue backend such as local, Redis, or SQLSpec. Set `watchdog_interval=None` if you run in immediate execution mode during tests.

See [Tasks and Queues Reference](../reference/tasks-and-queues.md) for the full `DurableWorkflowEngine` and `WorkflowStore` API.

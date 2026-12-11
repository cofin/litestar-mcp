---
title: Distributed Task Queues
---

# Distributed Task Queues

Run background MCP tasks on separate worker processes instead of inside your web server. Register `QueuePlugin` alongside `LitestarMCP` to dispatch task-enabled tool calls onto `litestar-queues`.

```python title="mcp_tasks_queue.py"
--8<-- "docs/examples/snippets/mcp_tasks_queue.py:example"
```

Adding `QueuePlugin` enables `QueueTaskExecutor` automatically unless you register a custom `task_dependency_provider`. When `MCPConfig.tasks` is left unset, the plugin turns tasks on and connects task storage to your app's store registry.

## Scoped Dependency Providers

If your `QueueConfig` sets a custom `task_dependency_provider`, the plugin leaves MCP tasks disabled by default and logs one startup warning. Regular tool calls keep working as normal.

To enable tasks on that app, pass `MCPTaskConfig(executor="in_process")` for local execution or register a custom executor. Pass `MCPConfig(tasks=False)` to silence the warning and keep tasks off.

## Customizing the Executor

Pass an explicit `QueueTaskExecutor` to `MCPTaskConfig` when you want a custom default queue name, attempt timeout, or user loader:

```python title="custom_executor.py"
from typing import Any

from litestar import Litestar
from litestar_queues import QueuePlugin

from litestar_mcp import LitestarMCP, MCPConfig, MCPTaskConfig
from litestar_mcp.queues import QueueTaskExecutor


async def load_user_from_db(owner_id: str) -> dict[str, Any]:
    """Load an application user from the task owner identifier."""
    raw_id = owner_id.removeprefix("user:")
    return {"id": raw_id, "roles": ["analyst"]}


app = Litestar(
    plugins=[
        QueuePlugin(),
        LitestarMCP(
            MCPConfig(
                tasks=MCPTaskConfig(
                    executor=QueueTaskExecutor(
                        queue="mcp_default",
                        timeout=1800,
                        principal_loader=load_user_from_db,
                    ),
                ),
            ),
        ),
    ],
)
```

The `queue` argument defaults to `"mcp"` and `timeout` defaults to 3600 seconds per attempt.

---

## Dedicated Tool Queues

Override the default queue on a controller or an individual tool to isolate slow or memory-heavy work. You can also force a fast tool to stay in process while other tools run on workers.

```python title="queue_routing.py"
from litestar import Controller, post

from litestar_mcp import mcp_tool


class AnalyticsController(Controller):
    """Route background MCP tasks to the heavy worker queue by default."""

    path = "/analytics"
    opt = {"mcp_task": True, "mcp_queue": "heavy"}

    @post("/backfill", mcp_tool="run_backfill")
    async def run_backfill(self, dataset: str) -> dict[str, str]:
        """Run on the controller default heavy queue."""
        return {"dataset": dataset, "status": "backfilled"}

    @mcp_tool("quick_ping", task=True, queue=False)
    @post("/ping")
    async def quick_ping(self) -> dict[str, str]:
        """Override the controller queue and run inside the web process."""
        return {"status": "ok"}
```

Pass `queue="heavy"` on `@mcp_tool` (or `mcp_queue="heavy"` on a route decorator) for a single handler override. Pass `queue=False` or `queue="in_process"` to keep that tool inside the web process.

---

## Caller Identity and Lifespan

Queue workers run without the original HTTP connection. Before enqueuing an attempt, the server captures the caller's user fields, auth claims, and `litestar-security` context into a serializable snapshot.

Inside the worker, the executor builds an internal HTTP scope and restores that identity before running guards, Litestar `Provide` dependencies, and Dishka request containers.

Supply `principal_loader` on `QueueTaskExecutor` when you need a fresh database lookup on every worker attempt, such as checking whether an account was suspended after enqueue time. When omitted, the worker restores the captured snapshot and also checks route dependencies named `current_user`, `user`, or `principal`.

!!! note "Keep Worker Lifespan Enabled"
    External queue workers must keep `WorkerConfig(run_app_lifespan=True)` enabled so Litestar startup hooks bind the task runtime, open shared stores, and initialize database pools before claiming jobs.

See [First-Party litestar-security Integration](../security/litestar-security.md) for security context details and [Production Deployment](../security/deployment.md) for external worker setup.

---

## Cancellation and Resume

Any web replica can cancel a running task or resume a paused task because task state lives in your shared store.

When a client sends `tasks/cancel`, the executor forwards a cancellation signal to the active queue job and marks the task cancelled once the worker stops.

When a tool returns `MCPInputRequiredResult`, the worker saves the paused state and frees itself immediately. Once the client answers through `tasks/update` on any web replica, the executor enqueues a fresh attempt with the saved state and responses attached.

See [Tasks and Queues Reference](../reference/tasks-and-queues.md) for full `QueueTaskExecutor` signatures.

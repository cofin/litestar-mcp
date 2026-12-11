---
title: MCP Tasks Extension
---

# MCP Tasks Extension

Turn long-running tools into background tasks that clients can poll, send input to, or cancel. Enable tasks in `MCPConfig` and mark any slow route with `mcp_task=True`.

```python title="task_tool.py"
from litestar import Litestar, post

from litestar_mcp import LitestarMCP, MCPConfig


@post("/reports/build", mcp_tool="build_report", mcp_task=True)
async def build_report(quarter: str) -> dict[str, str]:
    """Generate a quarterly report in the background."""
    return {"quarter": quarter, "status": "ready"}


app = Litestar(
    route_handlers=[build_report],
    plugins=[LitestarMCP(MCPConfig(tasks=True))],
)
```

---

## Task Lifecycle

When a task-capable client calls a marked tool, the server creates a task record and runs the handler outside the request.

--8<-- "tools/docs/includes/diagram-mcp-tasks-and-queues.html"

Adding `QueuePlugin` enables distributed task execution automatically unless the queue defines a custom dependency provider. See [Distributed Task Queues](distributed-task-queues.md) for queue setup and overrides.

---

## Task Modes

Control how each tool participates in background execution with `@mcp_tool` or route keyword arguments:

| Option | Mode | Behavior |
| :--- | :--- | :--- |
| `mcp_task=True` or `task_support="optional"` | Optional | Starts a background task for task-capable clients and runs inline for other clients |
| `task_support="required"` | Required | Requires task support on both client and server, rejecting other clients |
| `mcp_task=False` or omitted | Forbidden | Always runs inline inside the tool call request |

A task moves through five states: working, input required, completed, failed, and cancelled. Once a task reaches completed, failed, or cancelled, later updates are ignored.

---

## Progress and Logs

Tools running in the background can update `status_message` and emit live progress or log notifications through the active request context.

```python title="progress_task.py"
from litestar import post

from litestar_mcp import get_mcp_request_context, mcp_tool


@post("/datasets/reindex")
@mcp_tool("reindex_dataset", task=True)
async def reindex_dataset(dataset: str) -> dict[str, str]:
    """Reindex a dataset while reporting progress and log entries."""
    ctx = get_mcp_request_context()
    await ctx.log("info", {"phase": "scan", "dataset": dataset}, logger="indexer")
    await ctx.report_progress(1, total=2, message=f"Scanning {dataset}")
    await ctx.report_progress(2, total=2, message=f"Indexed {dataset}")
    return {"dataset": dataset, "status": "reindexed"}
```

When a call becomes a background task, the server saves the caller's progress_token, session_id, and log_level on the task dispatch record. Calling `ctx.report_progress` updates statusMessage on the task record and forwards progress notifications to the originating session stream.

Calling `ctx.log` sends threshold-filtered server log messages to that session stream or to opted-in `subscriptions/listen` streams. Both in-process tasks and distributed queue workers follow the same path.

---

## User Input

A running task can pause for approval or form input by returning `MCPInputRequiredResult`. The task enters the input required state until the client answers every requested item with `tasks/update`.

Once all items are answered, the task returns to working and resumes with the client's responses on the request context.

### Input Before Start

Some tools need confirmation before allocating a background task or enqueuing a worker job. Enable `tool_request_state` on `MCPConfig` and set `task_input_before_start=True` on `@mcp_tool`.

```python title="tool_task_input_before_start.py"
--8<-- "docs/examples/snippets/tool_task_input_before_start.py:example"
```

The first call runs inline and returns the confirmation challenge without creating a task record. When the client retries with the state handle and approval, the server verifies the handle and starts the task.

---

## Ownership and Versions

Every task record binds to the authenticated caller who created it. Another caller cannot inspect, update, or cancel someone else's task, and receives a generic not-found error so task IDs stay private.

Unauthenticated servers isolate anonymous callers only by random task IDs. Configure authentication middleware before exposing background tasks to multiple users.

Protocol behavior differs slightly across negotiated MCP revisions:

- On 2026-07-28 clients, task status, progress updates, and final results all return from `tasks/get`. Calling `tasks/list` or `tasks/result` returns JSON-RPC error -32601.
- On 2025-* clients, `tasks/list` paginates per-owner tasks through MCPTaskStore.list_tasks (capped by MCPTaskConfig.max_tasks_per_owner), and `tasks/result` returns terminal outputs through MCPTaskStore.get_result.

---

## Error Handling

Normal application failures inside a tool handler mark the task completed with `isError` set to true so the model can inspect the error text and recover. This covers invalid arguments, guard rejections, HTTP exceptions, and standard Python exceptions.

Explicit protocol errors mark the task failed with a structured JSON-RPC error payload instead.

New tasks default to a five-minute lifetime, capped at one hour, with a one-second suggested poll interval. Override these limits or supply a custom Litestar store through `MCPTaskConfig`.

For full `MCPTaskConfig`, `MCPTaskStore`, and `TaskRecord` options, see [Tasks and Queues Reference](../reference/tasks-and-queues.md).

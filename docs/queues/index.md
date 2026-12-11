---
title: Tasks, Queues & Workflows
---

# Tasks, Queues, and Workflows

Run slow tools, multi-step pipelines, and long agent turns outside the HTTP request cycle. Start with the built-in in-process runner during local development, then add `litestar-mcp[queues]` when work needs to scale across worker processes.

---

## Choosing an Execution Mode

Pick the execution model that fits your workload and deployment layout:

| Workload | Single-Process Default | Distributed Workers |
| :--- | :--- | :--- |
| **Background MCP tasks** | Built-in runner starts tasks inside the web process | `QueueTaskExecutor` runs tool attempts on queue workers |
| **Caller identity and DI** | Copies the request scope in memory for the task | Captures a caller snapshot and rebuilds user, guards, and DI in the worker |
| **Cancellation and resume** | Signals tasks in memory within the same process | Cancels running jobs and resumes paused tasks from any web replica |
| **Multi-step workflows** | `WorkflowEngine` runs independent steps in parallel in one process | `DurableWorkflowEngine` checkpoints each node and recovers stalled runs |
| **Long agent turns** | Runs turns inline during the HTTP chat request | `QueuedAgentChatController` returns HTTP 202 and streams events over channels |

Single-process mode needs no broker and works well for local development, stdio servers, and single-replica apps. Add `QueuePlugin` when multiple web replicas or separate worker pools share the load.

---

## How Tasks and Queues Connect

The diagram below shows how a task-enabled tool call flows from a web server through storage, workers, and live status updates.

--8<-- "tools/docs/includes/diagram-mcp-tasks-and-queues.html"

---

## Install the Queues Extra

Install the `queues` extra to add distributed MCP tasks, durable workflows, and queued agent turns:

=== "uv"

    ```bash
    uv add "litestar-mcp[queues]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[queues]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[queues]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[queues]"
    ```

---

## Guides in This Section

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3><a href="mcp-tasks.md">MCP Tasks Extension</a></h3>
      <p>Mark slow tools as background tasks, report progress, pause for user input, and isolate task ownership.</p>
    </div>
    <a href="mcp-tasks.md">MCP Tasks Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="distributed-task-queues.md">Distributed Task Queues</a></h3>
      <p>Connect QueuePlugin to run tool tasks on background workers with automatic caller rehydration and queue lanes.</p>
    </div>
    <a href="distributed-task-queues.md">Distributed Queues &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="durable-workflows.md">Durable DAG Workflows</a></h3>
      <p>Build multi-step Python and agent pipelines with per-node checkpoints and automatic watchdog recovery.</p>
    </div>
    <a href="durable-workflows.md">Durable Workflows &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="queued-agent-turns.md">Queued Agent Turns</a></h3>
      <p>Offload long agent turns to queue workers and resume SSE streams with Last-Event-ID.</p>
    </div>
    <a href="queued-agent-turns.md">Queued Agent Turns &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="../security/deployment.md">Production Deployment</a></h3>
      <p>Configure shared stores, cross-replica channels, external queue workers, and pre-deploy checks.</p>
    </div>
    <a href="../security/deployment.md">Deployment Guide &rarr;</a>
  </div>
</div>

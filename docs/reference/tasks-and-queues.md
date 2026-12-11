---
title: Tasks, Queues & Durable Workflows API
---

# Tasks, Queues, and Workflows API

API reference for the MCP Tasks protocol runtime and the optional `litestar_mcp.queues` execution layer for distributed tasks, durable workflows, and queued agent turns.

For guides, see [MCP Tasks](../queues/mcp-tasks.md), [Distributed Task Queues](../queues/distributed-task-queues.md), [Durable Workflows](../queues/durable-workflows.md), and [Queued Agent Turns](../queues/queued-agent-turns.md).

## Tasks Store and Executor

In-process tasks keep request metadata across updates and resume, while external executors receive selected protocol fields in `ToolTaskCall` and should validate request metadata before queuing work.

::: litestar_mcp.mcp.tasks.MCPTaskExecutor

::: litestar_mcp.mcp.tasks.MCPTaskRuntime

::: litestar_mcp.mcp.tasks.MCPTaskStore

::: litestar_mcp.mcp.tasks.TaskRecord

::: litestar_mcp.mcp.tasks.ToolTaskCall

::: litestar_mcp.mcp.tasks.TaskLookupError

::: litestar_mcp.mcp.tasks.TaskStateError

## Queue Executor

::: litestar_mcp.queues.mcp_tasks.QueueTaskExecutor

::: litestar_mcp.queues.mcp_tasks.run_mcp_tool_task

## Durable Workflows

::: litestar_mcp.queues.workflow.DurableWorkflowEngine

::: litestar_mcp.queues.workflow_store.WorkflowStore

::: litestar_mcp.queues.workflow_store.WorkflowRun

::: litestar_mcp.queues.workflow_store.NodeRecord

::: litestar_mcp.queues.dependencies.TaskDependencyChain

## Queued Agent Turns

::: litestar_mcp.queues.bridge.QueuedAgentChatController

::: litestar_mcp.queues.bridge.emit_agent_frame

::: litestar_mcp.queues.bridge.agent_turn_channel

::: litestar_mcp.queues.tasks.QueuedTurnManager

::: litestar_mcp.queues.tasks.QueuedTurn

::: litestar_mcp.queues.tasks.AgentRegistry

::: litestar_mcp.queues.tasks.PrincipalSnapshot

::: litestar_mcp.queues.tasks.run_agent_turn

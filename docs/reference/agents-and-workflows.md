---
title: Agents, Sessions & Workflows API
---

# Agents and Workflows API

API reference for `litestar_mcp.agent`, covering agent specs, the guarded runtime, HTTP chat streaming, session stores, model clients, and in-process DAG workflows. For HTTP provider adapters and resilience options, see [Model Providers & Resilience API](model-providers.md).

For guides, see [Agent Runtime & Turn Budgets](../agents/runtime-and-budgets.md), [Agent Groups & Handoffs](../agents/groups-and-handoffs.md), [Sessions & SSE Streaming](../agents/sessions-and-streaming.md), and [Durable Workflows](../queues/durable-workflows.md).

## Agents and Groups

::: litestar_mcp.agent.spec.Agent

::: litestar_mcp.agent.spec.AgentGroup

::: litestar_mcp.agent.spec.AgentMessage

::: litestar_mcp.agent.spec.ProviderReplay

## Runtime and Budgets

::: litestar_mcp.agent.runtime.AgentRuntime

::: litestar_mcp.agent.runtime.TurnRequest

::: litestar_mcp.agent.runtime.TurnResponse

::: litestar_mcp.agent.guards.TurnBudget

::: litestar_mcp.agent.guards.BudgetExceededError

## Chat Controller

::: litestar_mcp.agent.controller.AgentChatController

::: litestar_mcp.agent.controller.ChatRequest

::: litestar_mcp.agent.controller.TurnResult

::: litestar_mcp.agent.controller.SessionHistory

::: litestar_mcp.agent.controller.SessionNotFoundError

## Session Stores

::: litestar_mcp.agent.sessions.ANONYMOUS_OWNER

::: litestar_mcp.agent.sessions.SessionStore

::: litestar_mcp.agent.sessions.MemorySessionStore

::: litestar_mcp.agent.sessions.LitestarStoreSessionStore

## Model Clients

::: litestar_mcp.agent.models.ModelClient

::: litestar_mcp.agent.models.GoogleGenAIClient

::: litestar_mcp.agent.models.MockModelClient

::: litestar_mcp.agent.models.ModelDelta

::: litestar_mcp.agent.streaming.AgentStreamFrame

::: litestar_mcp.agent.streaming.iter_agent_stream

## DAG Workflows

::: litestar_mcp.agent.workflow.DynamicWorkflow

::: litestar_mcp.agent.workflow.WorkflowNode

::: litestar_mcp.agent.workflow.WorkflowEngine

::: litestar_mcp.agent.workflow.WorkflowContext

::: litestar_mcp.agent.workflow.StepResult

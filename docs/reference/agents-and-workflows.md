---
title: Agents, Sessions & Workflows API
---

# Agents and Workflows API

API reference for `litestar_mcp.agent`, covering agent specs, the guarded runtime, HTTP chat streaming, session stores, built-in model providers, and in-process DAG workflows.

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

## Model Providers

::: litestar_mcp.agent.providers.anthropic.AnthropicProvider

::: litestar_mcp.agent.providers.anthropic.AnthropicThinking

::: litestar_mcp.agent.providers.anthropic.AnthropicOutputConfig

::: litestar_mcp.agent.providers.responses.OpenAIProvider

::: litestar_mcp.agent.providers.responses.AzureOpenAIProvider

::: litestar_mcp.agent.providers.responses.OpenAIReasoning

::: litestar_mcp.agent.providers.chat.OpenAICompatibleProvider

::: litestar_mcp.agent.providers.chat.OpenRouterProvider

::: litestar_mcp.agent.providers.ollama.OllamaProvider

::: litestar_mcp.agent.providers.bedrock.BedrockProvider

::: litestar_mcp.agent.providers.bedrock.AwsCredentials

::: litestar_mcp.agent.providers.ProviderTransport

::: litestar_mcp.agent.providers.ProviderHTTPError

::: litestar_mcp.agent.providers.ProviderStreamError

## DAG Workflows

::: litestar_mcp.agent.workflow.DynamicWorkflow

::: litestar_mcp.agent.workflow.WorkflowNode

::: litestar_mcp.agent.workflow.WorkflowEngine

::: litestar_mcp.agent.workflow.WorkflowContext

::: litestar_mcp.agent.workflow.StepResult

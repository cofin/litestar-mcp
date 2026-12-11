---
title: Standalone MCP, Request State & Runtime API
---

# Standalone and Runtime API

API reference for the standalone `MCP` wrapper, request-state confirmation stores, tool-call hooks, and the Streamable HTTP controller and handler service. See [Plugin & Configuration API](plugin-and-config.md) for plugin settings and sessions.

For usage guides, see [Standalone MCP Applications](../getting-started/standalone.md) and [Configuration & Route Filtering](../learn/configuration.md).

## Standalone Wrapper

::: litestar_mcp.mcp.app.MCP

## Request State

::: litestar_mcp.mcp.request_state.MCPRequestStateConfig

::: litestar_mcp.mcp.request_state.MCPRequestStateStore

::: litestar_mcp.mcp.request_state.RequestStateRecord

::: litestar_mcp.mcp.request_state.RedisRequestStateStore

::: litestar_mcp.mcp.service.confirm_tool_call

## Tool Hooks

::: litestar_mcp.mcp.config.BeforeToolCallHook

::: litestar_mcp.mcp.config.AfterToolCallHook

## HTTP Transport and Service

::: litestar_mcp.mcp.routes.MCPController

::: litestar_mcp.mcp.service.MCPHandlerService

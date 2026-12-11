---
title: Standalone MCP, Request State & Runtime API
---

# Standalone MCP, Request State & Runtime API

API reference for the standalone `MCP` application wrapper, request-state confirmation stores (`MCPRequestStateConfig`, `MCPRequestStateStore`, `RequestStateRecord`, `RedisRequestStateStore`, `confirm_tool_call`), tool-call lifecycle hook protocols (`BeforeToolCallHook`, `AfterToolCallHook`), the Streamable HTTP `MCPController`, and `MCPHandlerService`. For `LitestarMCP`, `MCPConfig`, `MCPSession`, and `MCPSessionStore`, see [Plugin & Configuration API](plugin-and-config.md); for decorators and `Registry`, see [Primitives & Registry API](primitives-and-skills.md).

For usage guides, see [Standalone MCP Applications](../getting-started/standalone.md) and [Configuration & Route Filtering](../learn/configuration.md).

## Standalone Application Wrapper

::: litestar_mcp.mcp.app.MCP

## Request State & Confirmation

::: litestar_mcp.mcp.request_state.MCPRequestStateConfig

::: litestar_mcp.mcp.request_state.MCPRequestStateStore

::: litestar_mcp.mcp.request_state.RequestStateRecord

::: litestar_mcp.mcp.request_state.RedisRequestStateStore

::: litestar_mcp.mcp.service.confirm_tool_call

## Tool-Call Lifecycle Hooks

::: litestar_mcp.mcp.config.BeforeToolCallHook

::: litestar_mcp.mcp.config.AfterToolCallHook

## Streamable HTTP Transport & Handler Service

::: litestar_mcp.mcp.routes.MCPController

::: litestar_mcp.mcp.service.MCPHandlerService

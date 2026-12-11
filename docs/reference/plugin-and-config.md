---
title: Plugin & Configuration API
---

# Plugin and Configuration API

API reference for the `LitestarMCP` plugin, configuration models, session persistence, and protocol constants. See [Standalone MCP, Request State & Runtime API](request-state-and-sessions.md) for the standalone wrapper and HTTP handlers, or [Primitives & Registry API](primitives-and-skills.md) for route decorators and discovery.

For setup guides, see [Configuration & Route Filtering](../learn/configuration.md) and [Standalone MCP Applications](../getting-started/standalone.md).

## Plugin Lifecycle

::: litestar_mcp.mcp.plugin.LitestarMCP

## Configuration Models

::: litestar_mcp.mcp.config.MCPConfig

::: litestar_mcp.mcp.config.MCPOptKeys

::: litestar_mcp.mcp.config.MCPTaskConfig

::: litestar_mcp.mcp.config.MCPSkillsConfig

## Session Persistence

::: litestar_mcp.mcp.service.MCPSession

::: litestar_mcp.mcp.service.MCPSessionStore

## Protocol Constants

::: litestar_mcp.mcp.config.SUPPORTED_PROTOCOL_VERSIONS

::: litestar_mcp.mcp.config.UI_EXTENSION

::: litestar_mcp.mcp.config.UI_MIME_TYPE

::: litestar_mcp.mcp.routes.MCP_SESSION_ID_HEADER

::: litestar_mcp.mcp.service.SESSION_STORE_NAME

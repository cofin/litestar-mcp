---
title: Plugin & Configuration API
---

# Plugin & Configuration API

API reference for the `LitestarMCP` plugin, `MCPConfig` (including `auto_output_schema`, `filter_app_only_tools`, `ui_mime_types`, `enable_get_sse`, `session_ttl_seconds`, `logging`, `default_log_level`, `subscription_authorizer`, and `tool_request_state`), nested configuration models (`MCPOptKeys`, `MCPTaskConfig`, `MCPSkillsConfig` with `expose_as_prompts` and `list_changed`), `MCPSession`, `MCPSessionStore`, and protocol/session constants (`SUPPORTED_PROTOCOL_VERSIONS`, `UI_EXTENSION`, `UI_MIME_TYPE`, `MCP_SESSION_ID_HEADER`, `SESSION_STORE_NAME`). For standalone `MCP`, `MCPRequestStateConfig`, `confirm_tool_call`, lifecycle hooks, `MCPController`, and `MCPHandlerService`, see [Standalone MCP, Request State & Runtime API](request-state-and-sessions.md); for the discovery `Registry`, see [Primitives & Registry API](primitives-and-skills.md).

For architectural guidance and configuration examples, see [Configuration & Route Filtering](../learn/configuration.md) and [Standalone MCP Applications](../getting-started/standalone.md).

## Plugin Lifecycle

::: litestar_mcp.mcp.plugin.LitestarMCP

## Configuration Models

::: litestar_mcp.mcp.config.MCPConfig

::: litestar_mcp.mcp.config.MCPOptKeys

::: litestar_mcp.mcp.config.MCPTaskConfig

::: litestar_mcp.mcp.config.MCPSkillsConfig

## Session State & Persistence

::: litestar_mcp.mcp.service.MCPSession

::: litestar_mcp.mcp.service.MCPSessionStore

## Protocol & Session Constants

::: litestar_mcp.mcp.config.SUPPORTED_PROTOCOL_VERSIONS

::: litestar_mcp.mcp.config.UI_EXTENSION

::: litestar_mcp.mcp.config.UI_MIME_TYPE

::: litestar_mcp.mcp.routes.MCP_SESSION_ID_HEADER

::: litestar_mcp.mcp.service.SESSION_STORE_NAME

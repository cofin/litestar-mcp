---
title: Multi-Transport MCP Clients & Client OAuth API
---

# Multi-Transport MCP Clients & Client OAuth API

API reference for the unified outbound MCP client package (`litestar_mcp.mcp.transports`): shared transport protocol and base class (`MCPClientTransport`, `BaseMCPClientTransport`), Streamable HTTP, subprocess `stdio`, and legacy SSE transports (`StreamableHTTPTransport`, `StdioServerCommandPolicy`, `StdioClientTransport`, `LegacySSEClientTransport`), fail-closed `mcpServers` configuration loading (`MCPClientServerConfig`, `MCPClientConfigPolicy`, `MCPServersConfig`, `load_mcp_servers_config`, `build_transports_from_config`, `load_client_group`), collision-checked multi-server aggregation (`ToolNamespaceCollisionError`, `ClientGroup`), and client-side OAuth 2.1 authentication (`OAuthTokenSet`, `OAuthTokenStorage`, `MemoryOAuthTokenStorage`, `LitestarStoreOAuthTokenStorage`, `OAuthClientConfig`, `OAuthClientError`, `OAuthClientProvider`).

For related client, bridge, composition, and server-side OAuth APIs, see [A2A 1.0, Protocol Bridges & Transports API](a2a-and-bridges.md), [OAuth 2.1, Middleware & Readiness API](oauth-and-middleware.md), [Composition, Transforms, Proxy & OpenAPI API](composition-and-openapi.md), [Protocol Bridges](../agents/protocol-bridges.md), and [Stdio, HTTP Bridge & Tool Spec](../learn/stdio-and-bridge.md).

## Client Transports

::: litestar_mcp.mcp.transports.base.MCPClientTransport

::: litestar_mcp.mcp.transports.base.BaseMCPClientTransport

::: litestar_mcp.mcp.transports.streamable_http.StreamableHTTPTransport

::: litestar_mcp.mcp.transports.stdio.StdioServerCommandPolicy

::: litestar_mcp.mcp.transports.stdio.StdioClientTransport

::: litestar_mcp.mcp.transports.legacy_sse.LegacySSEClientTransport

## Configuration Loader

::: litestar_mcp.mcp.transports.config_loader.MCPClientServerConfig

::: litestar_mcp.mcp.transports.config_loader.MCPClientConfigPolicy

::: litestar_mcp.mcp.transports.config_loader.MCPServersConfig

::: litestar_mcp.mcp.transports.config_loader.load_mcp_servers_config

::: litestar_mcp.mcp.transports.config_loader.build_transports_from_config

::: litestar_mcp.mcp.transports.config_loader.load_client_group

## Multi-Server Client Aggregation

::: litestar_mcp.mcp.transports.group.ToolNamespaceCollisionError

::: litestar_mcp.mcp.transports.group.ClientGroup

## Client OAuth Provider and Token Storage

::: litestar_mcp.mcp.transports.oauth.OAuthTokenSet

::: litestar_mcp.mcp.transports.oauth.OAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.MemoryOAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.LitestarStoreOAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.OAuthClientConfig

::: litestar_mcp.mcp.transports.oauth.OAuthClientError

::: litestar_mcp.mcp.transports.oauth.OAuthClientProvider

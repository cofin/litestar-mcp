---
title: Multi-Transport MCP Clients & Client OAuth API
---

# Clients and Client OAuth API

API reference for `litestar_mcp.mcp.transports`, covering outbound Streamable HTTP, subprocess stdio, and legacy SSE transports, config loaders, multi-server client groups, and client OAuth token storage.

For guides and related APIs, see [Multi-Transport Client](../learn/multi-transport-client.md), [Stdio & HTTP Bridge](../learn/stdio-and-bridge.md), [Protocol Bridges](../agents/protocol-bridges.md), and [OAuth, Middleware & Readiness API](oauth-and-middleware.md).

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

## Client Aggregation

::: litestar_mcp.mcp.transports.group.ToolNamespaceCollisionError

::: litestar_mcp.mcp.transports.group.ClientGroup

## Client OAuth

::: litestar_mcp.mcp.transports.oauth.OAuthTokenSet

::: litestar_mcp.mcp.transports.oauth.OAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.MemoryOAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.LitestarStoreOAuthTokenStorage

::: litestar_mcp.mcp.transports.oauth.OAuthClientConfig

::: litestar_mcp.mcp.transports.oauth.OAuthClientError

::: litestar_mcp.mcp.transports.oauth.OAuthClientProvider

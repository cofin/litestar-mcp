---
title: Agent Client Protocol (ACP) API
---

# Agent Client Protocol (ACP) API

API reference for the Agent Client Protocol (`litestar_mcp.acp`) plugin, configuration, service, Streamable HTTP connection manager, outbound client, workspace handlers, WebSocket proxy controller, and bidirectional protocol bridges (`litestar_mcp.agent.bridges.acp`).

For conceptual guides and runnable examples, see [Agent Client Protocol (ACP)](../agents/acp.md) and [Protocol Bridges](../agents/protocol-bridges.md).

## Plugin and Configuration

::: litestar_mcp.acp.config.ACPConfig

::: litestar_mcp.acp.config.ACPMCPServerPolicy

::: litestar_mcp.acp.plugin.LitestarACP

## Service and Streamable HTTP Transport

::: litestar_mcp.acp.service.ACPService

::: litestar_mcp.acp.http_transport.ACPHTTPConnectionManager

## Outbound Client and Handlers

::: litestar_mcp.acp.client.ACPClient

::: litestar_mcp.acp.handlers.WorkspaceFilesystemHandler

## WebSocket Proxy Controller

::: litestar_mcp.acp.proxy.ACPProxyConfig

::: litestar_mcp.acp.proxy.ACPProxyController

## Protocol Bridges

::: litestar_mcp.agent.bridges.acp.agent_to_acp

::: litestar_mcp.agent.bridges.acp.acp_to_tools

::: litestar_mcp.agent.bridges.acp.acp_to_a2a

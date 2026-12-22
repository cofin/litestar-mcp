---
title: A2A 1.0, Protocol Bridges & Transports API
---

# A2A, Bridges, and Transports

API reference for the A2A 1.0 plugin, MCP and A2A protocol bridges, in-process stdio runners, the stdio-to-HTTP bridge, and the Streamable HTTP client.

For guides, see [Protocol Bridges](../agents/protocol-bridges.md), [A2A Protocol & HTTP+JSON](../agents/a2a-protocol.md), [Multi-Tenant A2A Routing](../agents/multi-tenancy.md), and [Stdio, HTTP Bridge & Tool Spec](../learn/stdio-and-bridge.md).

## A2A Plugin

::: litestar_mcp.a2a.config.A2AConfig

::: litestar_mcp.a2a.plugin.LitestarA2A

::: litestar_mcp.a2a.telemetry.build_a2a_plugins

## Protocol Bridges

::: litestar_mcp.agent.bridges.mcp.agent_to_mcp

::: litestar_mcp.agent.bridges.mcp.mcp_to_tools

::: litestar_mcp.agent.bridges.mcp.discover_mcp_tools

::: litestar_mcp.agent.bridges.a2a.agent_to_a2a

## Stdio Transport

::: litestar_mcp.mcp.stdio.MCPStdioContext

::: litestar_mcp.mcp.stdio.ASGIStreamingTransport

::: litestar_mcp.mcp.stdio.run_stdio_async

::: litestar_mcp.mcp.stdio.run_stdio

## HTTP Bridge

::: litestar_mcp.mcp.bridge.run_stdio_streamable_http_bridge

::: litestar_mcp.mcp.bridge.run_bridge

## Streamable HTTP Client

::: litestar_mcp.mcp.client.MCPStreamableHTTPClient

::: litestar_mcp.mcp.client.MCPClientError

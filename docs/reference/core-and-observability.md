---
title: Core Primitives & Observability API
---

# Core and Observability API

API reference for shared tool and context primitives, OpenTelemetry tracing, JSON helpers, JSON-RPC wire types, SSE subscriptions and logging, core exceptions, schema builders, and internal ASGI dispatch helpers.

For guides, see [Core Concepts](../getting-started/concepts.md) and [OpenTelemetry & Observability](../security/observability.md).

## Tool and Context

::: litestar_mcp.core.tools.Tool

::: litestar_mcp.core.tools.ToolCall

::: litestar_mcp.core.tools.ToolResult

::: litestar_mcp.core.tools.ToolArgumentError

::: litestar_mcp.core.tools.tool

::: litestar_mcp.core.context.ToolContext

## OpenTelemetry

::: litestar_mcp.core.observability.config.TelemetryConfig

::: litestar_mcp.core.observability.SpanManager

## JSON Serialization

::: litestar_mcp.core.serialization.encode_json

::: litestar_mcp.core.serialization.decode_json

::: litestar_mcp.core.serialization.to_json

::: litestar_mcp.core.serialization.from_json

## JSON-RPC and Streams

::: litestar_mcp.core.jsonrpc.JSONRPCRequest

::: litestar_mcp.core.jsonrpc.JSONRPCError

::: litestar_mcp.core.jsonrpc.JSONRPCErrorException

::: litestar_mcp.core.sse.SubscriptionManager

::: litestar_mcp.core.sse.MCPLogLevel

::: litestar_mcp.core.sse.MCP_LOG_LEVELS

::: litestar_mcp.core.sse.LOG_LEVEL_SEVERITY

::: litestar_mcp.core.sse.validate_log_level

::: litestar_mcp.core.sse.log_level_allows

## Exceptions and Validation

::: litestar_mcp.core.exceptions.LitestarMCPError

::: litestar_mcp.core.exceptions.BridgeConnectionError

::: litestar_mcp.core.exceptions.BridgeMessageTooLargeError

::: litestar_mcp.core.exceptions.MissingDependencyError

::: litestar_mcp.utils.validate_tool_descriptions

::: litestar_mcp.utils.get_all_mcp_metadata

::: litestar_mcp.core.schema_builder.typed_dict_to_json_schema

::: litestar_mcp.core.schema_builder.unwrap_root_object_schema

::: litestar_mcp.core.schema_builder.type_to_output_schema

::: litestar_mcp.core.schema_builder.generate_output_schema_for_handler

::: litestar_mcp.core.schema_builder.cached_output_schema_for_handler

## Internal ASGI Execution

::: litestar_mcp.mcp.executor.execute_tool

::: litestar_mcp.mcp.executor.execute_handler_response

::: litestar_mcp.mcp.executor.blank_http_scope

::: litestar_mcp.mcp.executor.MCPToolErrorResult

::: litestar_mcp.mcp.executor.MCPPathParamCoercionError

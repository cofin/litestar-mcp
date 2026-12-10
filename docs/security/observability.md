---
title: OpenTelemetry Tracing & Tool Callbacks
---

# OpenTelemetry Tracing & Tool Callbacks

`litestar-mcp` provides complementary observability, resilience, and readiness mechanisms across agent turns, MCP JSON-RPC dispatches, handlers, and background tasks:

1. **OpenTelemetry Tracing (`TelemetryConfig`, `MCPConfig.telemetry`, & `SpanManager`)**: Emits vendor-neutral OpenTelemetry spans with standard GenAI and MCP JSON-RPC semantic conventions (`gen_ai.operation.name`, `gen_ai.agent.name`, `gen_ai.tool.name`, `mcp.method.name`, `jsonrpc.protocol.version`, token usage, and turn metadata) across `AgentRuntime` turns, `JSONRPCRouter.dispatch`, tool executions, and custom instrumentation blocks.
2. **Composable MCP JSON-RPC Middleware (`MCPConfig.middleware` & `MCPMiddleware`)**: Wraps `JSONRPCRouter.dispatch` outer-to-inner across `2026-07-28` stateless requests, `2025-*` sessions, and `_progress_response` SSE streams with built-in caching, rate limiting, retry, error handling, timing, logging, and telemetry policies.
3. **Tool-Call Lifecycle Hooks (`MCPConfig.before_tool_call` & `MCPConfig.after_tool_call`)**: Runs synchronous or asynchronous callbacks around every MCP `tools/call` dispatch for structured audit logging, latency histograms, and request-state tagging.
4. **Structured MCP Server Logging (`MCPConfig.logging`, `logging/setLevel`, & `ctx.log`)**: Streams threshold-filtered RFC 5424 `notifications/message` diagnostics to authorized client sessions and opted-in subscription streams without leaking logs across principals or unrelated streams.
5. **Pre-Deployment Readiness Validation (`litestar mcp validate`)**: Audits OAuth 2.1 security, `allowed_hosts`, JSON Schema 2020-12 compliance, tool name lengths, `ToolAnnotations`, and description bounds before production rollout.

---

## Installing OpenTelemetry Support

Install the optional `opentelemetry` extra (`opentelemetry-api>=1.20.0`) using your package manager:

=== "uv"

    ```bash
    uv add "litestar-mcp[opentelemetry]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[opentelemetry]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[opentelemetry]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[opentelemetry]"
    ```

!!! note "Zero-Overhead No-Op Fallback"
    `SpanManager` resolves `opentelemetry.trace` lazily only when `TelemetryConfig(enable_spans=True)` is set. When `enable_spans=False` (the default) or `opentelemetry-api` is not installed in the environment, all `SpanManager` methods degrade gracefully to zero-allocation no-ops without raising `ImportError`.

---

## Configuring TelemetryConfig and SpanManager

`TelemetryConfig` (`litestar_mcp.core.observability.TelemetryConfig`) controls span emission, custom `TracerProvider` resolution, resource attributes, and the instrumentation scope name:

| `TelemetryConfig` Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `enable_spans` | `bool` | `False` | Enables OpenTelemetry span creation for agent turns, tool calls, and `SpanManager.span(...)` blocks. |
| `provider_factory` | `Callable[[], Any] or None` | `None` | Optional factory returning a custom OpenTelemetry `TracerProvider`. When `None`, `SpanManager` uses the global `opentelemetry.trace.get_tracer(tracer_name)`. |
| `resource_attributes` | `dict[str, Any]` | `{}` | Key-value attributes merged onto every span started by `SpanManager` (for example, `{"service.name": "notes-mcp", "deployment.environment": "production"}`). |
| `tracer_name` | `str` | `"litestar_mcp"` | Instrumentation scope name passed to `get_tracer(tracer_name)`. |

Pass a configured `SpanManager(telemetry)` to `AgentRuntime(..., span_manager=...)` and use it inside `MCPConfig` tool callbacks or route dependencies:

```python title="docs/examples/snippets/observability_telemetry.py"
--8<-- "docs/examples/snippets/observability_telemetry.py:example"
```

### Automatic MCP Server Tracing with MCPConfig.telemetry

Set `MCPConfig(telemetry=TelemetryConfig(enable_spans=True))` to trace every incoming MCP JSON-RPC request automatically. When `telemetry` is enabled, `MCPController` inserts `TelemetryMiddleware(telemetry=config.telemetry)` at index `0` (outermost) of the `JSONRPCRouter` middleware chain unless you already included a `TelemetryMiddleware` instance in `MCPConfig.middleware`.

Every dispatched frame—across `2026-07-28` stateless POSTs, `2025-*` sessions, and `_progress_response` SSE streams—starts an OpenTelemetry span via `SpanManager.start_mcp_span(...)` and activates it in context during execution.

---

## Emitted Span Hierarchy and GenAI Semantic Conventions

`SpanManager` (`litestar_mcp.core.observability.SpanManager`) and `litestar_mcp.core.observability.semantics` follow the OpenTelemetry Semantic Conventions for Generative AI systems (`SpanKind.INTERNAL`):

### Span Names

| Operation | `SpanManager` Method | Span Name Format | `gen_ai.operation.name` |
| :--- | :--- | :--- | :--- |
| **Agent Turn Execution** | `start_agent_span(agent_name, action="invoke_agent", ...)` | `invoke_agent <agent_name>` | `"invoke_agent"` |
| **Tool Execution** | `start_tool_span(tool_name, call_id=..., ...)` | `execute_tool <tool_name>` | `"execute_tool"` |
| **MCP JSON-RPC Dispatch** | `start_mcp_span(method, ...)` | `<method>` or `<method> <target>` | `"execute_tool"` (when `tool_name` is set) |
| **Custom Instrumentation Block** | `span(name, attributes=...)` / `start_span(name, attributes=...)` | `<name>` | *(caller-supplied)* |

### Span Attributes Reference

| Constant | Attribute Key | Emitted On | Value / Description |
| :--- | :--- | :--- | :--- |
| `GEN_AI_OPERATION_NAME` | `"gen_ai.operation.name"` | Agent, Tool, & `tools/call` MCP spans | `"invoke_agent"` for agent turns; `"execute_tool"` for tool invocations and `tools/call`. |
| `GEN_AI_AGENT_NAME` | `"gen_ai.agent.name"` | Agent spans | Name of the active `Agent` (`agent.name`). |
| `GEN_AI_CONVERSATION_ID` | `"gen_ai.conversation.id"` | Agent spans | Conversation `session_id` when present on the `TurnRequest`. |
| `GEN_AI_REQUEST_MODEL` | `"gen_ai.request.model"` | Agent spans | Requested model identifier (for example, `"gemini-3.8-flash"`). |
| `GEN_AI_PROVIDER_NAME` | `"gen_ai.provider.name"` | Agent spans | Model provider identifier (for example, `"google_genai"`). |
| `GEN_AI_USAGE_INPUT_TOKENS` | `"gen_ai.usage.input_tokens"` | Agent spans (`set_usage`) | Total prompt/input tokens consumed during the turn. |
| `GEN_AI_USAGE_OUTPUT_TOKENS` | `"gen_ai.usage.output_tokens"` | Agent spans (`set_usage`) | Total completion/output tokens produced during the turn. |
| `GEN_AI_TOOL_NAME` | `"gen_ai.tool.name"` | Tool & `tools/call` MCP spans | Registered name of the executed tool. |
| `GEN_AI_TOOL_CALL_ID` | `"gen_ai.tool.call.id"` | Tool spans | Model-assigned `call_id` correlating the tool invocation to the assistant turn. |
| `LITESTAR_MCP_AGENT_GROUP` | `"litestar_mcp.agent.group"` | Agent spans | Name of the owning `AgentGroup` when running a coordinator/specialist tree. |
| `LITESTAR_MCP_TURN_ID` | `"litestar_mcp.turn.id"` | Agent spans | Unique `turn_id` for the current turn execution. |
| `MCP_METHOD_NAME` | `"mcp.method.name"` | MCP JSON-RPC spans | JSON-RPC method name (for example, `"tools/call"` or `"resources/read"`). |
| `MCP_PROTOCOL_VERSION` | `"mcp.protocol.version"` | MCP JSON-RPC spans | Negotiated MCP protocol version (for example, `"2026-07-28"` or `"2025-11-25"`). |
| `MCP_SESSION_ID` | `"mcp.session.id"` | MCP JSON-RPC spans | Active `Mcp-Session-Id` when executing within a session-aware stream. |
| `MCP_RESOURCE_URI` | `"mcp.resource.uri"` | `resources/read` MCP spans | Requested resource URI extracted from `params["uri"]`. |
| `MCP_PROMPT_NAME` | `"mcp.prompt.name"` | `prompts/get` MCP spans | Requested prompt name extracted from `params["name"]`. |
| `JSONRPC_PROTOCOL_VERSION` | `"jsonrpc.protocol.version"` | MCP JSON-RPC spans | JSON-RPC protocol version (`"2.0"`). |
| `JSONRPC_REQUEST_ID` | `"jsonrpc.request.id"` | MCP JSON-RPC spans | Stringified JSON-RPC request `id` when present on the request. |
| `JSONRPC_ERROR_CODE` | `"jsonrpc.error.code"` | Failed MCP JSON-RPC spans | Integer JSON-RPC error code recorded by `TelemetryMiddleware` on `JSONRPCErrorException` or error responses. |
| `ERROR_TYPE` | `"error.type"` | Any failed span (`end_span` / MCP error) | Exception class name (`type(error).__name__`) or `"JSONRPCError"`; `end_span` also calls `span.record_exception(error)` and sets `Status(StatusCode.ERROR, str(error))`. |

---

## MCP JSON-RPC Middleware Pipeline

`MCPConfig.middleware` accepts an ordered sequence of `JSONRPCMiddleware` callables that wrap `JSONRPCRouter.dispatch` outer-to-inner. Because middleware operates at the JSON-RPC router layer rather than only on `tools/call`, every policy applies uniformly across `tools/*`, `resources/*`, `prompts/*`, `skills/*`, and `server/discover` for `2026-07-28` stateless POSTs, `2025-*` sessions, and `_progress_response` SSE streams (preserving `asyncio.CancelledError` propagation).

### Built-In Middleware Classes

`litestar_mcp.mcp.middleware` (and top-level `litestar_mcp`) exports seven composable middleware classes inheriting from `MCPMiddleware`:

| Middleware Class | Purpose | Key Parameters & Behavior |
| :--- | :--- | :--- |
| `TelemetryMiddleware` | OpenTelemetry MCP spans | Accepts `span_manager` or `telemetry` (`TelemetryConfig`). Calls `SpanManager.start_mcp_span` and records `JSONRPC_ERROR_CODE` and `ERROR_TYPE` on errors. |
| `LoggingMiddleware` | Structured stdlib logging | Accepts `logger`, `level` (`logging.INFO`), `include_payloads=False`, and `max_payload_length=512`. Logs method, request `id`, `session_id`, and elapsed duration. |
| `TimingMiddleware` | High-resolution latency hooks | Uses `time.perf_counter()` and invokes optional sync/async `on_timing(request, context, duration, error)` plus optional `logger` entries. |
| `ErrorHandlingMiddleware` | Exception-to-JSON-RPC normalization | Maps exceptions via `error_map`, runs optional `on_error` hook, and wraps unhandled exceptions into `INTERNAL_ERROR` (`include_traceback=False`, `handle_jsonrpc_errors=False`). |
| `RateLimitingMiddleware` | Per-key async token bucket | Requires `rate` (requests/sec); accepts `burst`, `methods`, `key_func`, and `clock`. Defaults bucket key to `owner_id or client_id or "anonymous"`; raises `JSONRPCErrorException` with `statusCode: 429` and `retryAfterSeconds`. |
| `RetryMiddleware` | Exponential-backoff retries | Retries `retryable_exceptions` (`(TimeoutError, ConnectionError, OSError)`) on `DEFAULT_RETRYABLE_METHODS` with `max_retries=2`, `base_delay_seconds=0.05`, `max_delay_seconds=2.0`, `backoff_multiplier=2.0`, and `jitter_ratio=0.0`. Never retries `asyncio.CancelledError` or `JSONRPCErrorException`. |
| `ResponseCachingMiddleware` | Litestar `Store` response cache | Caches `DEFAULT_CACHEABLE_METHODS` using SHA-256 keys (`ttl_seconds=60`, `cache_scope="private" or "public"`). Binds app store `MCP_CACHE_STORE_NAME` (`"litestar_mcp_cache"`) on startup, supports `invalidate()` epoch bumps without Store key listing, scopes private keys by `owner_id`, `protocol_version`, and `ui_capabilities`, and bypasses notifications and `progress_token` requests. |

### Configuring Middleware and Custom Hooks

Subclass `MCPMiddleware` to intercept `on_request` or method-specific hooks (`on_call_tool`, `on_read_resource`, `on_get_prompt`, `on_list_tools`, `on_list_resources`, `on_list_prompts`), and stack built-in middleware outer-to-inner on `MCPConfig`:

```python
import logging
from typing import Any

from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.core.jsonrpc import DispatchNext, JSONRPCRequest
from litestar_mcp.core.observability import TelemetryConfig
from litestar_mcp.mcp.middleware import (
    ErrorHandlingMiddleware,
    LoggingMiddleware,
    MCPMiddleware,
    RateLimitingMiddleware,
    ResponseCachingMiddleware,
    RetryMiddleware,
    TimingMiddleware,
)
from litestar_mcp.mcp.service import MCPRequestContext


class AuditToolMiddleware(MCPMiddleware):
    async def on_call_tool(
        self,
        request: JSONRPCRequest,
        context: MCPRequestContext,
        call_next: DispatchNext,
    ) -> dict[str, Any] | None:
        return await call_next(request, context)


config = MCPConfig(
    telemetry=TelemetryConfig(enable_spans=True),
    middleware=[
        ErrorHandlingMiddleware(),
        LoggingMiddleware(level=logging.INFO),
        TimingMiddleware(),
        AuditToolMiddleware(),
        RateLimitingMiddleware(rate=20.0, burst=40),
        ResponseCachingMiddleware(ttl_seconds=60, cache_scope="private"),
        RetryMiddleware(max_retries=2),
    ],
)
plugin = LitestarMCP(config)
```

---

## MCP Tool-Call Lifecycle Hooks

For MCP server observability independent of `AgentRuntime`, `MCPConfig` exposes `before_tool_call` (`BeforeToolCallHook`) and `after_tool_call` (`AfterToolCallHook`):

```python title="docs/examples/snippets/configuration_tool_callbacks.py"
--8<-- "docs/examples/snippets/configuration_tool_callbacks.py:example"
```

### Callback Signatures and Execution Order

1. **`before_tool_call(tool_name: str, arguments: dict[str, Any], request: Request[Any, Any, Any], /) -> Awaitable[None] | None`**:
   - Runs once before every `tools/call` execution, immediately after the synthesized internal HTTP `Request` is created and **before** route guards or dependencies run.
   - Receives a shallow copy of `arguments` so mutations inside the hook do not alter the arguments passed to the handler.
   - Useful for binding correlation IDs or audit metadata onto `request.state`.
2. **`after_tool_call(tool_name: str, arguments: dict[str, Any], request: Request[Any, Any, Any], /, *, result: Any, exception: Exception | None, duration: float) -> Awaitable[None] | None`**:
   - Runs inside a `finally` block after every `tools/call` attempt—whether the tool succeeded (`exception is None`), failed argument validation, was rejected by a `Guard` (`PermissionDeniedException` / `NotAuthorizedException`), or raised an unhandled exception.
   - `duration` is the monotonic elapsed wall-clock time in seconds (`float`) covering `before_tool_call`, guard evaluation, dependency resolution, and handler execution.
3. **Fault Isolation**:
   - Both hooks accept either synchronous functions or `async def` coroutines.
   - Any exception raised inside `before_tool_call` or `after_tool_call` is caught and logged by `litestar-mcp` so a failing metrics sink or audit logger never aborts a valid tool execution.

---

## Structured MCP Server Logging

When `MCPConfig.logging` is `True` (default, paired with `MCPConfig.default_log_level = "info"`), `LitestarMCP` advertises `capabilities.logging = {}` in `server/discover` and `initialize`, accepts RFC 5424 severity threshold updates, and streams structured `notifications/message` frames emitted via `await ctx.log(level, data, logger=None)`. Setting `MCPConfig(logging=False)` omits `capabilities.logging`, rejects `logging/setLevel` with `METHOD_NOT_FOUND` (`-32601`), and turns `ctx.log(...)` into a no-op.

### Severity Hierarchy and Client Threshold Control

`MCPLogLevel` follows the ascending RFC 5424 severity ordering from `"debug"` through `"emergency"`:

| Severity Rank | `MCPLogLevel` Literal | Typical Diagnostic Use |
| :--- | :--- | :--- |
| `0` | `"debug"` | Verbose step-by-step execution traces and query plans |
| `1` | `"info"` | Standard operational milestones (`default_log_level` default) |
| `2` | `"notice"` | Normal but notable configuration or catalog transitions |
| `3` | `"warning"` | Recoverable retries, rate-limit throttling, or fallback paths |
| `4` | `"error"` | Tool-level or upstream failures impacting the active request |
| `5` | `"critical"` | Subsystem outages or corrupted external dependencies |
| `6` | `"alert"` | Conditions requiring immediate operator intervention |
| `7` | `"emergency"` | Unrecoverable service-wide failure state |

Clients control their active log threshold according to their negotiated Streamable HTTP mode:

- **Session-Aware `2025-11-25`, `2025-06-18`, and `2025-03-26` (`logging/setLevel`)**: Clients send JSON-RPC `logging/setLevel` with `{"level": "warning"}`—or call `await client.set_logging_level("warning")` on `MCPStreamableHTTPClient`—to persist the new threshold on their `MCPSession` (unknown level names fail with `INVALID_PARAMS` `-32602`). Matching `notifications/message` frames stream over the session's `GET /mcp` SSE connection, scoped strictly to `owner_id` and `session_id`.
- **Stateless `2026-07-28` (`io.modelcontextprotocol/logLevel` & `subscriptions/listen`)**: Stateless requests supply per-request `params._meta["io.modelcontextprotocol/logLevel"]`, and `POST /mcp` `subscriptions/listen` streams opt into log notifications explicitly with `"notifications": {"logLevel": "info"}`. Subscription streams that omit `"logLevel"` receive zero `notifications/message` frames.

### Emitting Server Logs in Handlers and Background Tasks

Inside any MCP tool, resource, prompt, or promoted background task (both in-process and distributed `QueueTaskExecutor` workers), call `await ctx.log(level, data, logger=None)` on `get_mcp_request_context()`:

```python
from litestar import post

from litestar_mcp import LitestarMCP, MCPConfig, get_mcp_request_context


@post("/deployments", mcp_tool="rollout_service")
async def rollout_service(service: str) -> dict[str, str]:
    """Emit structured RFC 5424 diagnostics to the calling MCP session."""
    ctx = get_mcp_request_context()
    await ctx.log(
        "info",
        {"event": "rollout_started", "service": service},
        logger="deployments",
    )
    return {"service": service, "status": "deployed"}


config = MCPConfig(default_log_level="notice")
plugin = LitestarMCP(config)
```

---

## Pre-Deployment Readiness Validation

Before exposing a Litestar MCP server to remote clients or hosted playgrounds, run `litestar mcp validate` (backed by `validate_mcp_readiness`, `validate_tool_catalog`, and `validate_oauth_readiness` in `litestar_mcp.mcp.validator`) to audit your application's schemas, metadata, and OAuth 2.1 security configuration:

```bash
litestar --app my_app:app mcp validate --require-oauth --require-annotations --strict
```

| Check Category | What Is Verified | Key Flags |
| :--- | :--- | :--- |
| **OAuth 2.1 & Host Protection** | Checks `MCPConfig.oauth`, HTTPS `resource` and `authorization_servers` URLs, `bearer_methods_supported` (`"header"` required, `"query"` prohibited), `OAuthProxyConfig` dev flags (`allow_insecure_http`, `allow_private_networks`), and `MCPConfig.allowed_hosts`. | `--require-oauth`, `--strict` |
| **JSON Schema 2020-12** | Validates structural JSON Schema 2020-12 compliance (`type`, `$ref`, `$defs`, combinators, bounds) on every tool's `inputSchema` and `outputSchema`, enforcing root `"type": "object"`. | `--json`, `--strict` |
| **Tool Naming & Annotations** | Flags missing or duplicate names, whitespace/control characters, names exceeding `256` characters, and missing core `ToolAnnotations` hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`). | `--max-tool-name-length`, `--require-annotations` |
| **Description Bounds** | Runs `validate_tool_descriptions` against tool descriptions (`1000`), parameter descriptions (`750`), and output field descriptions (`300`), honoring configured `MCPConfig` bounds. | `--max-tool-description-length`, `--max-param-description-length`, `--max-output-field-description-length` |

Pass `--json` to emit a machine-readable `ReadinessReport` (`ok`, `tool_count`, `oauth_configured`, `error_count`, `warning_count`, and `issues`) in CI pipelines. See [CLI Reference](../reference/cli.md) and [Core Primitives & Observability API](../reference/core-and-observability.md) for full option and API signatures.

---
title: Observability & Readiness Checks
---

# Observability

Trace agent turns and MCP calls with OpenTelemetry, attach JSON-RPC middleware, stream structured server logs, and validate your server configuration before deploy.

```python title="observability_telemetry.py"
--8<-- "docs/examples/snippets/observability_telemetry.py:example"
```

---

## Installation

Install the optional `opentelemetry` extra when you want live spans exported to your collector:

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

When `enable_spans=False` (the default) or `opentelemetry-api` is not installed, `SpanManager` falls back to no-op calls without raising an import error.

---

## OpenTelemetry Tracing

Pass `MCPConfig(telemetry=TelemetryConfig(enable_spans=True))` to trace every incoming MCP JSON-RPC request automatically. `MCPController` wraps the router in `TelemetryMiddleware` so stateless calls, session calls, and SSE progress streams emit GenAI and MCP semantic spans.

Configure `resource_attributes`, `tracer_name`, or a custom `provider_factory` on `TelemetryConfig`, and pass `SpanManager` into `AgentRuntime` to trace multi-turn agent loops under the same provider. When a dynamic `provider_factory` changes the returned provider at runtime or in tests, `SpanManager` picks up the new provider automatically.

If your application initializes or swaps OpenTelemetry providers after import time, call `configure_tracer(...)` on `SpanManager` or `TelemetryMiddleware.span_manager`. It supports injecting a tracer, replacing a provider or factory, toggling span emission, or refreshing from the global trace provider without touching private attributes.

### Tracing A2A Requests

Pass the same configuration to `A2AConfig` to report a span for each A2A request:

```python title="a2a_tracing.py"
from litestar_mcp.a2a import A2AConfig
from litestar_mcp.core.observability import TelemetryConfig

config = A2AConfig(telemetry=TelemetryConfig(enable_spans=True, tracer_name="support-agent"))
```

The spans come from the OpenTelemetry plugin in `a2a-sdk`, and `tracer_name`, `resource_attributes`, and `provider_factory` apply to them. `agent_to_a2a` and `acp_to_a2a` take a `telemetry` argument.

Those settings do not apply in two cases:

- **An HTTP server span is already active**, for example from Litestar's OpenTelemetry plugin. The SDK adds the A2A name and attributes to that span instead of starting another one.
- **The SDK's global plugins already include `OpenTelemetryPlugin`**. That plugin keeps its own configuration, so requests are not traced twice.

If you create your own SDK request handler, pass the plugins to it instead:

```python title="a2a_handler_tracing.py"
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore

from litestar_mcp.a2a import build_a2a_plugins
from litestar_mcp.core.observability import TelemetryConfig


def build_handler(executor, card):
    """Create a request handler that traces each A2A request."""
    return DefaultRequestHandler(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=card,
        plugins=build_a2a_plugins(TelemetryConfig(enable_spans=True)),
    )
```

For the full list of span names and semantic attribute constants, see [Core and Observability Reference](../reference/core-and-observability.md).

---

## Middleware and Hooks

Attach ordered `MCPMiddleware` instances to `MCPConfig.middleware` to wrap every JSON-RPC call outer-to-inner:

- **TelemetryMiddleware**: Starts OpenTelemetry spans and records JSON-RPC error codes.
- **LoggingMiddleware**: Logs method names, request IDs, session IDs, and durations through stdlib logging.
- **TimingMiddleware**: Measures request duration and calls your timing hook.
- **ErrorHandlingMiddleware**: Maps application exceptions into structured JSON-RPC errors.
- **RateLimitingMiddleware**: Applies a per-owner async token bucket and returns HTTP 429 retry metadata.
- **RetryMiddleware**: Retries transient network errors with exponential backoff on safe methods.
- **ResponseCachingMiddleware**: Caches eligible read responses in a Litestar store scoped by owner and protocol version.

See [OAuth 2.1 and Middleware Reference](../reference/oauth-and-middleware.md) for all middleware parameters and subclass hooks.

For lightweight audit logging or metrics around `tools/call` without writing middleware, register `before_tool_call` and `after_tool_call` on `MCPConfig`:

- `before_tool_call` runs after request synthesis and before guards, receiving a shallow copy of the arguments.
- `after_tool_call` always runs in a `finally` block with the result, any exception, and elapsed seconds.
- Exceptions raised inside either callback are caught and logged so observability code never breaks a tool call.

---

## Server Logging

Server logging is enabled by default (`MCPConfig(logging=True, default_log_level="info")`). Valid levels run in ascending order: debug, info, notice, warning, error, critical, alert, and emergency.

Session clients update their threshold through `logging/setLevel` (or `client.set_logging_level`), while stateless 2026-07-28 calls pass `io.modelcontextprotocol/logLevel` in request metadata or subscribe with a log level. Matching `notifications/message` frames route only to the caller's own session or subscription stream.

Call `await ctx.log(level, data, logger=...)` inside any handler or background task:

```python title="server_logging.py"
from litestar import post
from litestar.di import NamedDependency
from litestar.params import FromQuery

from litestar_mcp import LitestarMCP, MCPConfig, MCPRequestContext


@post("/deployments", mcp_tool="rollout_service")
async def rollout_service(
    service: FromQuery[str],
    mcp_context: NamedDependency[MCPRequestContext],
) -> dict[str, str]:
    """Emit a structured log message to the calling MCP client."""
    await mcp_context.log(
        "info",
        {"event": "rollout_started", "service": service},
        logger="deployments",
    )
    return {"service": service, "status": "deployed"}


plugin = LitestarMCP(MCPConfig(default_log_level="notice"))
```

See [Core and Observability Reference](../reference/core-and-observability.md) for the log-level helpers and constants.

---

## Readiness Checks

Run `litestar mcp validate` (powered by `validate_mcp_readiness`) in CI before exposing your server to remote clients:

```bash
litestar --app my_app:app mcp validate --require-oauth --require-annotations --strict
```

The validator audits four areas and supports `--json` for CI pipelines:

- **OAuth and host checks**: Verifies HTTPS metadata URLs, header-only bearer transport, host allowlists, and disabled dev flags.
- **JSON Schema checks**: Validates every tool input and output schema against JSON Schema 2020-12.
- **Tool names and annotations**: Catches duplicate or overlong tool names and missing tool annotation hints.
- **Description bounds**: Verifies tool, parameter, and output field descriptions stay within configured length limits.

See [CLI Reference](../reference/cli.md) and [OAuth 2.1 and Middleware Reference](../reference/oauth-and-middleware.md) for all flags and `ReadinessReport` fields.

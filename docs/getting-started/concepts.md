---
title: Core Architectural Concepts
---

# Core Concepts

`litestar-mcp` runs as a Litestar plugin rather than a separate sidecar process. Your route handlers define both the HTTP API and the MCP catalog, and every tool call executes inside Litestar.

---

## Request Pipeline

When a client calls a tool or prompt over HTTP or stdio, the MCP router builds an in-memory ASGI request and dispatches it through your Litestar app:

--8<-- "tools/docs/includes/diagram-request-pipeline.html"

This design keeps four behaviors consistent across HTTP and MCP traffic:

1. **One security boundary**: Authentication middleware, app guards, and route guards run on every MCP call.
2. **In-memory dispatch**: Calls stay in process without opening loopback network sockets.
3. **Full request lifecycle**: Lifecycle hooks, validation, exception handlers, and tracing wrap every invocation.
4. **Automatic identity forwarding**: Authorization headers, user state, and trace context carry into the target route.

---

## Plugin Ordering

Place `LitestarMCP` after any plugin that adds tags, wraps routes, or registers dependencies so tool discovery sees the final handler metadata:

```python title="plugin_order.py"
from litestar import Litestar, get
from litestar.config.app import AppConfig
from litestar.plugins import InitPluginProtocol
from litestar_mcp import LitestarMCP


class TaggingPlugin(InitPluginProtocol):
    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        app_config.tags.append("public")
        return app_config


@get("/items", mcp_tool="list_items")
async def list_items() -> list[str]:
    """Return available item names."""
    return ["espresso", "latte"]


app = Litestar(
    route_handlers=[list_items],
    plugins=[TaggingPlugin(), LitestarMCP()],
)
```

!!! important "Order matters during startup"
    Tool discovery runs inside `on_app_init`. Register security, serialization, and DI plugins before `LitestarMCP` so their route metadata is visible when schemas are built.

---

## Dependency Injection

Internal dependencies are stripped from the public MCP JSON Schema so model clients only see user arguments:

| Pattern | Schema Visibility | Runtime Resolution |
| :--- | :--- | :--- |
| Litestar `Provide` | Stripped for internal services; kept when the provider reads user inputs | Resolved by Litestar per request |
| Dishka `FromDishka` | Always stripped from public schemas | Resolved from the request container, including queue workers |
| Litestar `Dependency` | Stripped when backed by an internal provider | Resolved by Litestar per request |
| `Request` and `State` | Always stripped from public schemas | Provided from the in-memory ASGI request |
| `ToolContext` | Always stripped from public schemas | Injected by the MCP router and task execution with user, tenant, roles, scopes, and session IDs |

See the [Core & Observability Reference](../reference/core-and-observability.md) for the full `ToolContext` API.

---

## OpenAPI and Filtering

Marked routes remain normal Litestar endpoints and stay visible in OpenAPI unless you pass `include_in_schema=False`. The `/mcp` route itself is hidden from OpenAPI by default, and your live OpenAPI document is exposed as the built-in `litestar://openapi` resource.

You can narrow the exposed MCP catalog in `MCPConfig` without editing route decorators:

| Option | Behavior |
| :--- | :--- |
| `include_tags` | Expose only handlers carrying at least one listed tag |
| `exclude_tags` | Hide handlers carrying any listed tag |
| `include_operations` | Expose only listed tool names or operation IDs |
| `exclude_operations` | Hide listed tool names or operation IDs |

!!! warning "Filtering is not access control"
    Tag and operation filters shape catalog discovery at startup. For caller or tenant permissions, configure authentication and guards as shown in [Security & Operations](../security/index.md).

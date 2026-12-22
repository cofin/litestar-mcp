---
title: A2A 1.0 Protocol & HTTP+JSON
---

# A2A Protocol

`LitestarA2A` mounts an Agent-to-Agent (A2A) server directly inside your Litestar app using the official `a2a-sdk` package. It serves agent card discovery, JSON-RPC 2.0, and HTTP+JSON REST routes through your existing Litestar middleware and guards. A2A 1.0 and 0.3 clients can both call the same agent.

Install `litestar-mcp[a2a]`, then register the plugin with an `AgentCard` and an `AgentExecutor` or request handler:

```python title="a2a_plugin.py"
--8<-- "docs/examples/snippets/a2a_plugin.py:example"
```

When you pass an executor directly, the plugin wraps it in a default request handler and in-memory task store automatically.

--8<-- "tools/docs/includes/diagram-a2a-interoperability.html"

---

## Endpoints

A2A 1.0 requests send the `A2A-Version: 1.0` header. A request with `0.3`, `0.3.0`, or no version header uses A2A 0.3. JSON-RPC notifications without an ID return HTTP 204 without invoking your handler.

| Surface | Route Paths | Purpose |
| :--- | :--- | :--- |
| Discovery | `GET /.well-known/agent-card.json` | Public agent card with ETag caching and 304 responses |
| JSON-RPC 2.0 | `POST /a2a` and `/a2a/{tenant}` | All unary and SSE streaming methods |
| HTTP+JSON Messages and Tasks | `/a2a/message:send`, `:stream`, `/a2a/tasks` | REST messaging, streaming, task lookup, cancel, and subscribe |
| Push Configs and Extended Card | `/a2a/tasks/{id}/pushNotificationConfigs`, `/a2a/extendedAgentCard` | Push webhook configuration and authenticated extended card |

When `enable_http_json` is enabled (the default), every HTTP+JSON route also registers a tenant-prefixed path. See [Multi-Tenant A2A Routing](multi-tenancy.md) for tenant resolution and authorization patterns.

---

## Configuration and Security

Pass an `A2AConfig` instance to customize routes, guards, tenant headers, and caching:

- **Mount paths**: Customize the base mount path (`path`) and public card path (`agent_card_path`).
- **Access control**: Protect execution routes with Litestar `guards`, `auth`, or `route_opt` while setting public card options separately through `agent_card_route_opt`.
- **Transport toggles**: Turn off REST routes with `enable_http_json=False` or include A2A routes in OpenAPI with `include_in_schema=True`.
- **Tracing**: Pass a `TelemetryConfig` as `telemetry` to report an OpenTelemetry span for each request. See [Tracing A2A Requests](../security/observability.md#tracing-a2a-requests).
- **Tenant verification**: Pass a `context_builder` callback to verify tenant membership and enrich the call context before handlers run.

Litestar applies your application's CSRF policy to unsafe A2A requests while leaving GET card discovery open. Cookie-session clients must send the configured CSRF token. For machine clients without session cookies, exempt A2A routes via `route_opt` on plain Litestar apps or pick allowed mechanisms via `auth` with `SecurityPlugin`. See [Mechanism Policies and CSRF](../security/litestar-security.md#mechanism-policies-and-csrf).

See [A2A, Bridges & Transports API](../reference/a2a-and-bridges.md) for the full configuration reference.

---

## Protocol Versions

A2A 1.0 changed the method names and message format, so a 0.3 client cannot call a 1.0-only server. Some platforms still use 0.3, including Gemini Enterprise. The plugin serves both versions from the same URLs, and there is nothing to configure.

- **Agent card**: The public card keeps your 1.0 interfaces and adds the fields that 0.3 clients read, such as `protocolVersion` and `url`.
- **JSON-RPC**: 0.3 clients post to the same path with the 0.3 method names.
- **HTTP+JSON**: 0.3 clients use the same routes under `/a2a/v1`, for example `/a2a/v1/message:send`. The 0.3 extended card is at `/a2a/v1/card`.

Guards, authentication, file rules, and stored tasks are shared. Your `context_builder` also runs for both versions, and `context.state["method"]` always holds the 1.0 name. One rule therefore covers every client:

| A2A 0.3 method | Name in your callback |
| :--- | :--- |
| `message/send` | `SendMessage` |
| `message/stream` | `SendStreamingMessage` |
| `tasks/get` | `GetTask` |
| `tasks/cancel` | `CancelTask` |
| `tasks/resubscribe` | `SubscribeToTask` |
| `tasks/pushNotificationConfig/set` | `CreateTaskPushNotificationConfig` |
| `tasks/pushNotificationConfig/get` | `GetTaskPushNotificationConfig` |
| `tasks/pushNotificationConfig/list` | `ListTaskPushNotificationConfigs` |
| `tasks/pushNotificationConfig/delete` | `DeleteTaskPushNotificationConfig` |
| `agent/getAuthenticatedExtendedCard` | `GetExtendedAgentCard` |

---

## Agent Card Caching

During application startup, the plugin validates your agent card and pre-renders its JSON payload:

- **Interface check**: At least one supported interface must advertise an absolute HTTP or HTTPS URL for protocol version 1.0 whose path ends with your configured mount path.
- **ETag caching**: Responses include a quoted SHA-256 ETag and a Cache-Control header controlled by `agent_card_max_age`. Matching If-None-Match requests return HTTP 304 Not Modified.
- **Route collision guard**: Startup raises an error if another route already occupies the A2A mount path or agent card path.

!!! note
    A2A agent card skills advertise high-level agent capabilities to peer agents. They are separate from MCP Agent Skills (`SKILL.md` bundles) covered in [Agent Skills](../learn/skills.md).

---

## Streaming and Extensions

Streaming calls and background tasks can outlive the initial HTTP route return. Inside an executor, open your own database sessions or Dishka request scopes from the verified call context rather than relying on request-scoped HTTP dependencies. On app shutdown, the plugin closes the request handler automatically when it defines an async close method.

Declare supported extensions on the agent card capabilities list. Clients request them with the `A2A-Extensions` header, and missing required extensions fail automatically before your handler runs.

To activate a requested extension, store its URI in `context.state["a2a_activated_extensions"]` before returning a response or yielding the first SSE event:

```python title="activate_extension.py"
from typing import Any

EXTENSION_URI = "https://example.com/extensions/workspace-label"


def enable_workspace_extension(context: Any) -> None:
    """Activate the workspace-label extension when requested by the client."""
    if EXTENSION_URI in context.requested_extensions:
        context.state["a2a_activated_extensions"] = {EXTENSION_URI}
```

The plugin verifies that every activated URI was both advertised and requested, then sends the sorted URIs back in the A2A-Extensions response header.

---
title: Discovery & Streamable HTTP
---

# Discovery and Streamable HTTP

`LitestarMCP` serves one Streamable HTTP endpoint (default `/mcp`) that handles both stateless 2026-07-28 discovery and session-backed 2025-11-25, 2025-06-18, and 2025-03-26 clients.

```python title="discovery_endpoints.py"
--8<-- "docs/examples/snippets/discovery_endpoints.py:example"
```

## Stateless vs Sessions

Both protocol families share the same endpoint and in-memory ASGI dispatch pipeline, while handling capability discovery and server notifications differently:

| Behavior | Stateless 2026-07-28 | Session-Aware 2025-11-25, 2025-06-18, 2025-03-26 |
| :--- | :--- | :--- |
| Discovery | `server/discover` over stateless POST | `initialize` issuing `Mcp-Session-Id`, then initialized notification |
| Server SSE stream | POST `subscriptions/listen` with event filters | HTTP GET with SSE Accept header and session ID |
| Subscriptions | Filtered URIs and list flags on the listen stream | Session-scoped `resources/subscribe` and unsubscribe calls |
| Log level | Per-request log level metadata | Session-scoped `logging/setLevel` calls |
| Session teardown | HTTP DELETE returns 204 no-op | HTTP DELETE deletes the session, closes SSE, and returns 204 |
| Routing headers | `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, `Mcp-Param-*` | Session ID header after handshake, optional protocol version |

## Testing with Curl

Send a stateless discovery call with routing headers for 2026-07-28, or initialize a session and open a server event stream for 2025-11-25:

=== "2026-07-28 (Stateless Discovery)"

    ```bash
    curl -sS -X POST http://127.0.0.1:8000/mcp \
      -H "Content-Type: application/json" \
      -H "Accept: application/json, text/event-stream" \
      -H "MCP-Protocol-Version: 2026-07-28" \
      -H "Mcp-Method: server/discover" \
      -d '{
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {
          "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "curl", "version": "1.0"}
          }
        }
      }'
    ```

=== "2025-11-25 (Session Handshake and SSE)"

    ```bash
    curl -sSi -X POST http://127.0.0.1:8000/mcp \
      -H "Content-Type: application/json" \
      -H "Accept: application/json, text/event-stream" \
      -d '{
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
          "protocolVersion": "2025-11-25",
          "capabilities": {},
          "clientInfo": {"name": "inspector", "version": "1.0"}
        }
      }'

    curl -N http://127.0.0.1:8000/mcp \
      -H "Accept: text/event-stream" \
      -H "MCP-Protocol-Version: 2025-11-25" \
      -H "Mcp-Session-Id: <session-id-from-initialize>"
    ```

## Stateless Mode

Requests using version 2026-07-28 include protocol version and client capabilities in request metadata along with matching HTTP routing headers:

- The protocol version header must match the protocol version inside request metadata.
- The method header must match the JSON-RPC method field.
- The target name header is required for named calls such as tools, resources, prompts, skills, and task operations.
- Parameter headers mirror any tool input field annotated with `x-mcp-header`.

Calling initialize or ping with 2026-07-28 headers returns HTTP 404 with a method-not-found error. For live server events, clients open a `text/event-stream` response through POST subscriptions with filter flags and URI lists.

## Session Mode

Clients targeting 2025-11-25, 2025-06-18, or 2025-03-26 negotiate capabilities through initialize. The server saves an owner-bound session record expiring after `session_ttl_seconds` (default 3600 seconds) and returns the session ID header.

Subsequent requests include that session ID header. Unknown, expired, or cross-user session IDs return HTTP 404 so clients re-initialize without learning whether another user's session exists.

When `enable_get_sse` is enabled (the default), sending HTTP GET to `/mcp` with `Accept: text/event-stream` and a valid session ID opens a server event stream. That stream delivers resource update events, server log messages, progress updates, task notices, and list-changed events.

| GET Request Condition | HTTP Status | Reason |
| :--- | :--- | :--- |
| Valid session, origin, and SSE Accept header | 200 OK | Opens event stream with periodic keepalive frames |
| Server GET SSE disabled or missing Accept header | 405 Method Not Allowed | Stream endpoint disabled or Accept header omitted |
| Accept header excludes SSE media type | 406 Not Acceptable | Client requested a non-SSE response format |
| Disallowed Origin or Host header | 403 Forbidden | Blocked by `allowed_origins` or `allowed_hosts` |
| Unknown, expired, or wrong-user session ID | 404 Not Found | Session invalid; client should re-initialize |
| Active streams at `subscription_max_streams` | 503 Service Unavailable | Per-process stream limit reached |

Sending HTTP DELETE to the endpoint with a session ID deletes the stored session, closes its open SSE streams, and returns HTTP 204.

## Discovery Endpoints

MCP capability discovery happens over HTTP POST to `/mcp` rather than a static well-known file. Complementary protocols mount their own discovery paths when enabled:

- **OAuth Protected Resource Metadata**: Served at `/.well-known/oauth-protected-resource` when OAuth is enabled. See [OAuth 2.1](../security/oauth.md) and [Litestar Security](../security/litestar-security.md).
- **A2A Agent Card**: Served at `/.well-known/agent-card.json` when A2A support is enabled. See [A2A Protocol](../agents/a2a-protocol.md).

## Next Steps

- [Stdio and HTTP Bridge](stdio-and-bridge.md): Run the same app over local stdio or bridge a remote HTTP server.
- [Resources and URI Templates](resources.md): Broadcast resource updates and authorize subscriptions from Python.
- [Plugin and Configuration Reference](../reference/plugin-and-config.md): Session store, timeout, origin, and host allowlist options.

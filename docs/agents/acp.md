---
title: Agent Client Protocol (ACP)
---

# Agent Client Protocol

`LitestarACP` exposes a Litestar agent, agent group, or runtime over the Agent Client Protocol (ACP) for editors and terminal clients. It serves WebSocket sessions on `/acp`, newline-delimited stdio sessions via the CLI, an outbound client, a WebSocket proxy, and an optional Streamable HTTP transport.

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:server"
```

Select the **ACP: Editor & Agent** tab below to see how an editor talks to your Litestar agent over stdio or WebSocket:

--8<-- "tools/docs/includes/diagram-a2a-interoperability.html"

---

## Installation

The base package includes the ACP server plugin, WebSocket and stdio serving, subprocess clients, workspace handlers, and bridges. Install `litestar-mcp[acp]` when you need outbound WebSocket connections or the stdio-to-WebSocket CLI bridge:

=== "uv"

    ```bash
    uv add "litestar-mcp[acp]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[acp]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[acp]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[acp]"
    ```

---

## Stdio and CLI Bridge

At startup, the plugin mounts the WebSocket endpoint on your configured path, registers `acp_service` for dependency injection, and maps any co-installed `LitestarMCP` skills and prompts into ACP slash commands.

Run your app over stdio for local editor or terminal clients:

```bash
uv run litestar --app docs.examples.acp.main:app acp stdio
```

Bridge a local stdio editor to a running ACP WebSocket server (requires the `acp` extra):

```bash
uv run litestar --app docs.examples.acp.main:app acp bridge --base-url http://127.0.0.1:8000
```

Pass `--endpoint` instead of a base URL to connect to a remote WebSocket URL, along with bearer token or custom header flags:

```bash
uv run litestar --app docs.examples.acp.main:app acp bridge --endpoint ws://127.0.0.1:8000/acp
```

---

## Security Defaults

`ACPConfig` defaults to safe settings for inbound origins, persistent permissions, client-supplied MCP servers, and HTTP transport exposure:

| Option | Default | Purpose |
| :--- | :--- | :--- |
| `allowed_hosts` / `allowed_origins` | Empty | Allowlists for Host and Origin headers on WebSocket and HTTP requests |
| `guards` / `auth` | Empty / None | Litestar route guards and auth policies applied to ACP endpoints |
| `mcp_server_policy` | Reject all | Controls whether clients can pass MCP server entries during session setup |
| `allow_persistent_approvals` | False | Enables or hides persistent allow-always and reject-always permission choices |
| `store_name` / `session_ttl_seconds` | None / 3600 | Optional Litestar store for session metadata and its expiration TTL |
| `enable_http_transport` | False | Opt-in switch to mount Streamable HTTP routes alongside WebSockets |

Sessions are scoped to the authenticated user on each connection. Unauthenticated connections share one anonymous owner, so configure guards or auth for any multi-user deployment.

When `store_name` is set, per-session metadata stays safe across multiple workers. Because the per-owner session index lives under one store key, concurrent updates from different workers can temporarily omit a session from session listings until its next turn.

See [Agent Client Protocol API](../reference/acp.md) for every configuration field.

---

## Outbound Client

Use `ACPClient` to connect to an external ACP agent over a subprocess or WebSocket. Pass a `timeout` to `prompt` to bound turn execution; timeouts or cancellations automatically send a cancel request to stop the agent.

Inbound agent callbacks for files, terminals, and permissions default to disabled. Pass `WorkspaceFilesystemHandler` to confine file reads and writes inside a single root folder:

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:client"
```

---

## Proxy and Bridges

- **WebSocket proxy**: Mount `ACPProxyController` to proxy authenticated clients to an upstream ACP agent while stripping untrusted client MCP server lists by default.
- **Agent to ACP**: Call `agent_to_acp` to wrap an agent or group into a configured ACP plugin.
- **ACP to tools**: Call `acp_to_tools` to expose a connected ACP client as a reusable agent tool with per-owner sessions.
- **ACP to A2A**: Call `acp_to_a2a` (with the `a2a` extra) to publish a connected ACP client as an A2A 1.0 server.

---

## Streamable HTTP

Set `enable_http_transport=True` on your ACP config to mount Streamable HTTP routes alongside the WebSocket endpoint on the same path:

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:http_transport"
```

| Method | Required Headers | Behavior |
| :--- | :--- | :--- |
| `POST /acp` | JSON content type, plus `Acp-Connection-Id` after initialize | Creates owner-bound connections and sessions, or streams prompt updates over SSE |
| `GET /acp` | SSE Accept header and connection ID | Opens an SSE stream for session updates and server-to-client requests |
| `DELETE /acp` | Connection ID | Closes the connection and active streams with HTTP 204 |

Each HTTP connection stays in memory on the worker that handled initialization. In multi-worker deployments, route requests carrying the same connection ID back to that worker so they do not hit HTTP 404.

For full signatures and config models, see [Agent Client Protocol API](../reference/acp.md).

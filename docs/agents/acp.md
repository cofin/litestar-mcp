---
title: Agent Client Protocol (ACP)
---

# Agent Client Protocol (ACP)

`LitestarACP` (`litestar_mcp.acp.LitestarACP`) exposes a Litestar `Agent`, `AgentGroup`, or `AgentRuntime` over the **Agent Client Protocol (ACP, `protocolVersion: 1`)** using JSON-RPC 2.0. The plugin serves WebSocket sessions on `/acp` and newline-delimited `stdio` sessions via the Litestar CLI. It also provides an outbound `ACPClient`, an authenticated WebSocket proxy, MCP/A2A bridges, and an opt-in Streamable HTTP transport.

```mermaid
flowchart LR
    Editor["Editor or CLI Client"] -->|stdio or WebSocket| Plugin["LitestarACP Plugin"]
    Plugin --> Service["ACPService"]
    Service --> Runtime["AgentRuntime"]
    Service -.->|fs, terminal, permission| Editor
    Runtime --> Bridges["MCP Tools & A2A Bridges"]
```

---

## Installation

The base `litestar-mcp` package includes `LitestarACP`, `ACPService`, WebSocket and `stdio` transports, `ACPClient.from_subprocess`, `WorkspaceFilesystemHandler`, `ACPProxyController`, `agent_to_acp`, `acp_to_tools`, and the opt-in Streamable HTTP transport.

=== "uv"

    ```bash
    uv add litestar-mcp
    ```

=== "pip"

    ```bash
    pip install litestar-mcp
    ```

=== "pdm"

    ```bash
    pdm add litestar-mcp
    ```

=== "poetry"

    ```bash
    poetry add litestar-mcp
    ```

Install the optional `acp` extra when you need outbound WebSocket client connections (`ACPClient.from_websocket`) or the `stdio`-to-WebSocket CLI bridge (`litestar acp bridge`):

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

## Quickstart with LitestarACP

Pass an `Agent`, `AgentGroup`, or pre-built `AgentRuntime` to `LitestarACP` alongside an `ACPConfig`:

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:server"
```

When the application initializes, `LitestarACP` mounts the WebSocket handler at `ACPConfig.path` (default `"/acp"`), registers `acp_service` for dependency injection, and projects any co-installed `LitestarMCP` `SkillCatalog` and prompts into ACP slash commands.

Run the same application over newline-delimited `stdio` for local editor or CLI clients:

```bash
uv run litestar --app docs.examples.acp.main:app acp stdio
```

Bridge a local `stdio` ACP client to a running WebSocket server (requires `litestar-mcp[acp]`):

```bash
uv run litestar --app docs.examples.acp.main:app acp bridge --base-url http://127.0.0.1:8000
```

To bridge to an explicit remote WebSocket URL instead of the local app's ACP endpoint path, pass `--endpoint` to `acp bridge`. It accepts optional `--bearer-env`, `--bearer-cmd`, and `--header` flags:

```bash
uv run litestar --app docs.examples.acp.main:app acp bridge --endpoint ws://127.0.0.1:8000/acp
```

---

## Configuration and Security Defaults

`ACPConfig` (`litestar_mcp.acp.ACPConfig`) fails closed on inbound host/origin checks, persistent permission approvals, client-supplied MCP servers, and HTTP transport activation:

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `path` | `str` | `"/acp"` | Base mount path for the ACP WebSocket endpoint (and opt-in Streamable HTTP routes). Must start with `/`. |
| `name` | `str` | `"litestar-acp"` | Server implementation name advertised during `initialize`. |
| `version` | `str` | package version | Server implementation version advertised during `initialize`. |
| `allowed_hosts` | `tuple[str, ...]` | `()` | Optional allowlist of `Host` header values accepted on WebSocket and HTTP requests. |
| `allowed_origins` | `tuple[str, ...]` | `()` | Optional allowlist of exact `Origin` header values accepted on WebSocket and HTTP requests. |
| `max_message_bytes` | `int` | `4194304` | Maximum inbound JSON-RPC message size in bytes (4 MiB). |
| `max_pending_requests` | `int` | `64` | Maximum concurrent outbound server-to-client RPC requests in flight per connection. |
| `client_rpc_timeout` | `float` | `60.0` | Positive finite timeout in seconds for outbound server-to-client RPC requests. |
| `session_ttl_seconds` | `int` | `3600` | Positive TTL in seconds applied to persisted ACP session metadata. |
| `allow_persistent_approvals` | `bool` | `False` | Whether to advertise persistent `allow_always` and `reject_always` permission options. |
| `mcp_server_policy` | `ACPMCPServerPolicy` | fail-closed | Governs client-supplied `mcpServers` in `session/new` and `session/load`. |
| `enable_http_transport` | `bool` | `False` | Mount the opt-in Streamable HTTP transport (`POST`, `GET` SSE, `DELETE`) on `path`. |
| `guards` | `Sequence[Guard]` | `()` | Litestar route guards applied to ACP routes. |
| `auth` | `Any or None` | `None` | Optional authentication policy merged into `opt["auth"]` on ACP routes. |
| `route_opt` | `dict[str, Any]` | `{}` | Extra Litestar `opt` entries merged onto ACP routes. |
| `include_in_schema` | `bool` | `False` | Whether to include ACP HTTP routes in the application's OpenAPI schema. |
| `stream_cleanup_timeout` | `float` | `5.0` | Positive finite seconds allowed for cooperative SSE producer cleanup. |
| `store_name` | `str or None` | `None` | Optional Litestar `Store` name used to persist `ACPSessionIndex` metadata. |

`ACPMCPServerPolicy` defaults to `allow_http=False`, `allow_stdio=False`, and `allowed_hosts=()`, so `session/new`, `session/load`, `session/resume`, and `session/fork` reject any client-supplied `mcpServers` unless explicitly opted in. `initialize` advertises `mcpCapabilities` (`http` and `sse`) as `false` because the server validates accepted entries without connecting to them or adding their tools to the turn yet.

Sessions are scoped to the authenticated principal of the connection. Connections without a principal share one anonymous owner, so they can list and load each other's sessions. Configure `guards` or `auth` on `ACPConfig` for any deployment that serves more than one user.

With `store_name` set, session metadata is stored per session and is safe to read and update from several workers. The per-owner session list behind `session/list` is a single `Store` key, so concurrent writes for one owner from different workers can leave a session out of the list until it is next used.

---

## Outbound ACPClient and Workspace Handlers

Use `ACPClient` (`litestar_mcp.acp.ACPClient`) to connect to an external ACP agent over a subprocess (`ACPClient.from_subprocess`) or WebSocket (`ACPClient.from_websocket`, requires `litestar-mcp[acp]`).

`ACPClient.prompt` waits for the agent to finish the turn. Pass `timeout=` to set a deadline; when it expires or the caller is cancelled, the client sends `session/cancel` so the agent stops the turn. Other requests use `request_timeout` (60 seconds by default) from `from_subprocess` and `from_websocket`.

Inbound agent callbacks (`fs/*`, `terminal/*`, and `session/request_permission`) default to `None` on `ACPClient` and fail closed unless you pass an explicit handler such as `WorkspaceFilesystemHandler` (which confines file reads and writes strictly within `root`):

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:client"
```

---

## Proxy Controller and Protocol Bridges

- **Authenticated WebSocket Proxy (`ACPProxyController`)**: Configure `ACPProxyConfig` with an `upstream_factory` and mount `create_acp_proxy_controller(config)` to proxy authenticated browser or editor WebSocket sessions to an upstream ACP agent. By default `allow_client_mcp_servers=False` strips untrusted client `mcpServers` entries, while `mcp_server_injector` can inject tenant-scoped MCP servers on session creation.
- **Agent to ACP (`agent_to_acp`)**: Convenience helper in `litestar_mcp.agent.bridges.acp` that wraps an `Agent` or `AgentGroup` in an `AgentRuntime` and returns a configured `LitestarACP` plugin with `allowed_hosts`, `allowed_origins`, `guards`, `auth`, and `route_opt`.
- **ACP to Tools (`acp_to_tools`)**: Wraps a connected `ACPClient` as a callable `Tool` (`acp_prompt` by default) that lazily creates one ACP session per calling owner, reuses it on later calls, and streams `agent_message_chunk` updates into a structured tool result.
- **ACP to A2A (`acp_to_a2a`)**: Exposes a connected `ACPClient` as an A2A 1.0 `LitestarA2A` plugin with streaming artifact updates and cooperative cancellation (requires `litestar-mcp[a2a]`).

---

## Streamable HTTP Transport

Set `enable_http_transport=True` on `ACPConfig` to mount the opt-in Streamable HTTP transport profile alongside the default WebSocket handler on `ACPConfig.path`:

```python title="docs/examples/acp/main.py"
--8<-- "docs/examples/acp/main.py:http_transport"
```

When enabled, `LitestarACP` initializes an `ACPHTTPConnectionManager` and mounts a controller with `StreamCleanupMiddleware` exposing three HTTP verbs on `ACPConfig.path`:

| HTTP Method | Required Headers | Behavior |
| :--- | :--- | :--- |
| `POST /acp` | `Content-Type: application/json`, plus `Acp-Connection-Id` after `initialize` | `initialize` creates an owner-bound connection and returns `Acp-Connection-Id`. `session/new` returns `Acp-Session-Id`. `session/prompt` with `Accept: text/event-stream` streams SSE events; JSON-RPC notifications and responses return `202 Accepted`. |
| `GET /acp` | `Accept: text/event-stream`, `Acp-Connection-Id` | Opens an owner-bound SSE stream delivering `session/update` notifications and correlated outbound server-to-client requests (`session/request_permission`, `fs/*`, `terminal/*`). |
| `DELETE /acp` | `Acp-Connection-Id` | Closes the owner-bound connection and active SSE streams, returning `204 No Content`. |

All HTTP ACP routes enforce `Host` and `Origin` allowlists, Litestar `guards`, `auth`, `route_opt`, and `max_message_bytes`.

An HTTP connection lives in the worker process that handled `initialize`. When the application runs more than one worker, route every request that carries the same `Acp-Connection-Id` to that worker; a request that reaches another worker gets `404`.

For full class and function signatures, see the [Agent Client Protocol (ACP) API Reference](../reference/acp.md).

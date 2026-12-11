---
title: Multi-Transport MCP Clients & OAuth
---

# Multi-Transport MCP Clients & OAuth

`litestar_mcp.mcp.transports` provides a unified async outbound client layer spanning **Streamable HTTP**, **subprocess stdio**, and **legacy two-endpoint SSE**, alongside fail-closed `mcpServers` configuration loading, collision-checked multi-server aggregation via `ClientGroup`, client-side **OAuth 2.1** authentication (`OAuthClientProvider`), and direct tool discovery for `Agent` runtimes.

## Unified Client Transport Protocol

Every outbound client implements the `MCPClientTransport` protocol (sharing cursor pagination and primitive helpers via `BaseMCPClientTransport`):

- **Common Async Surface**: `__aenter__` / `__aexit__`, `initialize(capabilities=...)`, `request(method, params)`, `notify(method, params)`, `list_tools()`, `call_tool(name, arguments)`, `list_resources()`, `list_resource_templates()`, `read_resource(uri)`, `list_prompts()`, `get_prompt(name, arguments)`, `close()`, and cached `tools`.
- **Automatic Pagination and Result Extraction**: Every `list_*` helper follows `nextCursor` across up to 1,000 pages with cursor cycle detection. `call_tool` raises `MCPClientError(message, data=response)` when `isError` is truthy, returns `structuredContent` when present, unwraps a single text block to `str`, or returns the `content` block list.
- **Composable Downstream**: All transports and `ClientGroup` also satisfy `RemoteMCPClient`, so they plug directly into `create_proxy(...)`, `discover_mcp_tools(...)`, and `mcp_to_tools(...)`.

| Client Class | Wire Transport | Default Protocol Version | Primary Security Controls |
| :--- | :--- | :--- | :--- |
| `StreamableHTTPTransport` | Streamable HTTP (`POST` + SSE / `GET` / `DELETE`) | `"2026-07-28"` | `OutboundURLPolicy`, live DNS check, `follow_redirects=False`, `auth` or `token_provider` |
| `StdioClientTransport` | Local subprocess `stdin` / `stdout` JSON-RPC lines | `"2025-11-25"` | `StdioServerCommandPolicy` command allowlist, env scrubbing, bounded frames, no shell |
| `LegacySSEClientTransport` | Legacy `GET /sse` + announced `POST` endpoint | `"2025-03-26"` | Same-origin `event: endpoint` enforcement, `OutboundURLPolicy`, `follow_redirects=False` |
| `ClientGroup` | Aggregator over named `MCPClientTransport` children | First child version | Collision-checked namespacing (`ToolNamespaceCollisionError`), atomic rollback on startup |

## Streamable HTTP Client Transport

`StreamableHTTPTransport` wraps `MCPStreamableHTTPClient` with fail-closed `OutboundURLPolicy` validation, refused HTTP `3xx` redirects, and mutually exclusive `auth` (`httpx2.Auth`, such as `OAuthClientProvider`) or `token_provider` support:

```python
from litestar_mcp import OutboundURLPolicy, StreamableHTTPTransport


async def fetch_remote_tools() -> list[dict[str, object]]:
    """Connect to a remote Streamable HTTP MCP server and list its tools."""
    policy = OutboundURLPolicy(allowed_hosts=("mcp.example.com",))
    async with StreamableHTTPTransport(
        "https://mcp.example.com/mcp",
        url_policy=policy,
        headers={"X-Client-Env": "production"},
        protocol_version="2026-07-28",
    ) as client:
        await client.initialize()
        return await client.list_tools()
```

Use `protocol_version="2025-11-25"` (or `"2025-06-18"` / `"2025-03-26"`) for session-aware upstream servers; `StreamableHTTPTransport.session_id` exposes the negotiated `Mcp-Session-Id` and sends `DELETE` teardown on exit. For in-process testing against a Litestar app, pass `transport=ASGIStreamingTransport(app)` instead of opening a socket.

## Subprocess Stdio Client Transport

`StdioClientTransport` launches local MCP servers with `asyncio.create_subprocess_exec` (never a shell) and exchanges newline-delimited JSON-RPC 2.0 frames over `stdin` and `stdout`. Every command is validated against a fail-closed `StdioServerCommandPolicy`:

```python
from litestar_mcp import StdioClientTransport
from litestar_mcp.mcp.transports import StdioServerCommandPolicy


async def run_local_stdio_tool() -> object:
    """Spawn an allowlisted local stdio MCP server and invoke a tool."""
    policy = StdioServerCommandPolicy(
        allowed_commands=("uvx",),
        allowed_env_keys=("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"),
        max_frame_bytes=4 * 1024 * 1024,
        request_timeout=30.0,
        shutdown_timeout=5.0,
    )
    async with StdioClientTransport(
        "uvx",
        args=("my-mcp-server", "--read-only"),
        env={"MCP_LOG_LEVEL": "warning"},
        policy=policy,
    ) as client:
        await client.initialize()
        return await client.call_tool("status", {})
```

`StdioClientTransport` enforces four runtime defenses by default:

- **Fail-Closed Command Allowlists**: `StdioServerCommandPolicy()` defaults to `allowed_commands=()` and `require_allowlist=True`, rejecting every command until explicitly allowlisted. NUL/CR/LF bytes, `.` or `..` segments, and relative paths containing separators are rejected; absolute executable paths must match `allowed_commands` verbatim.
- **Environment Scrubbing**: The child process inherits only host variables listed in `allowed_env_keys` (`("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")` by default), then overlays explicit `env={...}` overrides.
- **Bounded Frames and Crash Diagnostics**: Outgoing frames are serialized under a write lock, and incoming `stdout` lines are read incrementally against `max_frame_bytes` (default `16 MiB`). An oversized frame raises `BridgeMessageTooLargeError` and terminates the subprocess immediately. Child `stderr` is drained continuously into an 8 KiB tail ring buffer attached to unexpected-exit `MCPClientError` diagnostics.
- **Graceful Shutdown and Server Requests**: `close()` cancels background readers, closes `stdin`, waits up to `shutdown_timeout`, sends `SIGTERM`, and escalates to `SIGKILL` inside a shielded cancel scope. Server-initiated `ping` requests receive `{}` automatically, and notifications forward to an optional `notification_handler`.

## Legacy SSE Client Transport

`LegacySSEClientTransport` connects to older MCP servers exposing a persistent `GET /sse` event stream (`event: endpoint` followed by `event: message`) paired with a separate `POST` message endpoint:

```python
from litestar_mcp import LegacySSEClientTransport, OutboundURLPolicy


async def connect_legacy_sse() -> list[dict[str, object]]:
    """Connect to a legacy two-endpoint SSE MCP server with same-origin checks."""
    policy = OutboundURLPolicy(allowed_hosts=("legacy.example.com",))
    async with LegacySSEClientTransport(
        "https://legacy.example.com/sse",
        url_policy=policy,
        endpoint_timeout=15.0,
        request_timeout=60.0,
    ) as client:
        await client.initialize()
        return await client.list_tools()
```

Before sending any JSON-RPC `POST`, `LegacySSEClientTransport` resolves the server-announced `event: endpoint` URI against `sse_url` and enforces **same-origin validation** (scheme, normalized IDNA/IPv6 hostname, and effective port). Any cross-origin endpoint raises `URLPolicyError` unless `allow_cross_origin_endpoint=True` is explicitly set, and both `sse_url` and the resolved `post_endpoint` must satisfy `url_policy` (including live DNS checks) with HTTP redirects disabled (`follow_redirects=False`).

## Fail-Closed MCP Servers Configuration Loader

Use `load_mcp_servers_config`, `build_transports_from_config`, and `load_client_group` to parse standard `{"mcpServers": {...}}` configuration mappings, JSON strings/bytes, or local `Path` files into frozen `MCPServersConfig` / `MCPClientServerConfig` models:

```python
from pathlib import Path

from litestar_mcp import (
    MCPClientConfigPolicy,
    OutboundURLPolicy,
    load_client_group,
    load_mcp_servers_config,
)
from litestar_mcp.mcp.transports import StdioServerCommandPolicy

config_policy = MCPClientConfigPolicy(
    allow_http=True,
    allow_sse=False,
    allow_stdio=True,
    url_policy=OutboundURLPolicy(allowed_hosts=("mcp.example.com",)),
    stdio_policy=StdioServerCommandPolicy(allowed_commands=("uvx",)),
    max_servers=16,
    max_config_bytes=262_144,
)

parsed_config = load_mcp_servers_config(Path("mcp_servers.json"), policy=config_policy)
group = load_client_group(Path("mcp_servers.json"), policy=config_policy)
```

`MCPClientConfigPolicy()` is **fail-closed on every axis**:

- `allow_http=False`, `allow_sse=False`, and `allow_stdio=False` disable all transports until explicitly permitted.
- `url_policy=OutboundURLPolicy()` and `stdio_policy=StdioServerCommandPolicy()` reject unallowlisted URLs, private IPs, and unallowlisted subprocess commands at load time.
- `max_config_bytes` (`1 MiB` default, checked via `stat().st_size` before reading files) and `max_servers` (`32` default) bound resource consumption.
- Server entries enabling OAuth (`"oauth": true` or `{"enabled": true, "scopes": [...]}`) require an explicit `oauth_factory(server_config) -> OAuthClientProvider` callback when calling `build_transports_from_config` or `load_client_group`.

## Aggregating Servers with ClientGroup

`ClientGroup` combines multiple heterogeneous `MCPClientTransport` instances behind one async context manager and unified `MCPClientTransport` interface:

```python
from litestar_mcp import (
    ClientGroup,
    OutboundURLPolicy,
    StdioClientTransport,
    StreamableHTTPTransport,
)
from litestar_mcp.mcp.transports import StdioServerCommandPolicy


async def query_multi_server_group() -> tuple[list[dict[str, object]], object]:
    """Aggregate HTTP and stdio MCP servers behind a collision-checked ClientGroup."""
    group = ClientGroup(
        {
            "billing": StreamableHTTPTransport(
                "https://billing.example.com/mcp",
                url_policy=OutboundURLPolicy(allowed_hosts=("billing.example.com",)),
            ),
            "files": StdioClientTransport(
                "uvx",
                args=("filesystem-mcp",),
                policy=StdioServerCommandPolicy(allowed_commands=("uvx",)),
            ),
        },
        separator="_",
        strict_collisions=True,
    )
    async with group:
        await group.initialize()
        tools = await group.list_tools()
        invoice = await group.call_tool("billing_get_invoice", {"invoice_id": "inv-42"})
        return tools, invoice
```

- **Atomic Lifecycle**: `__aenter__` opens every child transport and rolls back already-opened children if any child fails to start. `__aexit__` and `close()` shut down every child inside a shielded cancel scope even if one child raises.
- **Reversible Namespacing**: Tools and prompts are prefixed as `{server}{separator}{name}`. Resources and RFC 6570 URI templates rewrite `{scheme}://{rest}` to `{scheme}://{server}/{rest}` (or `mcp-group://{server}/{uri}` when no URI scheme is present) and unwrap back to the original URI on `read_resource(...)`.
- **Collision Detection**: If two servers produce the same post-namespacing identifier (for example, server `a` exposing tool `b_c` and server `a_b` exposing tool `c`), `ClientGroup` raises `ToolNamespaceCollisionError` when `strict_collisions=True` (default), or logs a warning and keeps the first route when `strict_collisions=False`.
- **Raw Wire Forwarding**: `group.request(...)` forwards `tools/call`, `resources/read`, and `prompts/get` directly to the owning child's `request()` so full `content`, `structuredContent`, `isError`, and `_meta` envelopes stay intact when backing `create_proxy(group)`.

## Client OAuth and Token Persistence

`OAuthClientProvider` implements `httpx2.Auth`, plugging directly into `StreamableHTTPTransport(..., auth=oauth)` and `LegacySSEClientTransport(..., auth=oauth)` to automate MCP OAuth 2.1 authentication:

- **RFC 9728 and Authorization Server Discovery**: Parses `WWW-Authenticate: Bearer` challenges (`resource_metadata`, `scope`, `error="insufficient_scope"`), fetches RFC 9728 Protected Resource Metadata (falling back to `/.well-known/oauth-protected-resource`), and discovers RFC 8414 or OIDC Authorization Server metadata while verifying exact `issuer` equality and PKCE `S256` support.
- **CIMD, Static Client ID, or RFC 7591 DCR**: Set `use_cimd=True` with an HTTPS `client_id` URL containing a non-empty path to use a Client ID Metadata Document without DCR, supply a static `client_id` (and optional `client_secret`), or omit `client_id` to register automatically via RFC 7591 Dynamic Client Registration (cached for `registration_ttl_seconds`, default 7 days).
- **PKCE S256, RFC 8707 Resource Binding, and RFC 9207 Issuer Checks**: Generates a cryptographic PKCE `S256` verifier/challenge and CSRF `state`, binds RFC 8707 `resource` to the canonical MCP server URI on authorize, token, and refresh calls, invokes your async `authorization_handler(authorization_url) -> callback_url`, verifies constant-time `state` equality and RFC 9207 `iss` parameters, and exchanges the code for tokens.
- **Stampede-Safe Refresh and Bounded Retries**: Serializes refresh and re-authorization per canonical server URI with `asyncio.Lock` double-checked locking, proactively refreshes tokens within `token_skew_seconds` (`30.0`s), retries at most once on HTTP `401 Unauthorized` or `403 Forbidden` (`error="insufficient_scope"` step-up), and enforces `OAuthClientConfig.url_policy` (HTTPS-only, public-network-only by default, redirects refused).

### Persisting Tokens with Litestar Store

By default `OAuthClientProvider` uses `MemoryOAuthTokenStorage`. For multi-worker or restart-safe services, pass any Litestar `Store` (such as `RedisStore` or `MemoryStore`) directly to `storage=`—`OAuthClientProvider` wraps it automatically in `LitestarStoreOAuthTokenStorage`, persisting single-writer SHA-256 keys (`mcp-client-oauth:tok:<sha256>` and `mcp-client-oauth:reg:<sha256>`) with explicit integer TTLs:

```python
from litestar.stores.memory import MemoryStore
from litestar_mcp import (
    OAuthClientConfig,
    OAuthClientProvider,
    OutboundURLPolicy,
    StreamableHTTPTransport,
)


async def handle_browser_redirect(authorization_url: str) -> str:
    """Complete interactive OAuth consent and return the final callback URL."""
    raise NotImplementedError(f"Open {authorization_url} in a browser and capture the redirect URL")


async def connect_with_oauth() -> list[dict[str, object]]:
    """Authenticate against a protected MCP server using OAuthClientProvider and Litestar Store."""
    store = MemoryStore()
    oauth = OAuthClientProvider(
        OAuthClientConfig(
            redirect_uri="http://127.0.0.1:8765/callback",
            client_name="workspace-agent",
            scopes=("mcp:tools",),
            use_cimd=False,
        ),
        storage=store,
        authorization_handler=handle_browser_redirect,
    )
    async with (
        oauth,
        StreamableHTTPTransport(
            "https://mcp.example.com/mcp",
            auth=oauth,
            url_policy=OutboundURLPolicy(allowed_hosts=("mcp.example.com",)),
        ) as client,
    ):
        await client.initialize()
        return await client.list_tools()
```

## Equipping Agents with Multi-Transport Tools

`discover_mcp_tools(...)` and `mcp_to_tools(...)` accept any `MCPClientTransport` (`StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`, or `ClientGroup`) alongside `MCPStreamableHTTPClient`, `httpx2.AsyncClient`, or a URL string. Pass `initialize=True` whenever the transport requires an MCP handshake before listing tools:

```python
from litestar_mcp import ClientGroup, OutboundURLPolicy, StreamableHTTPTransport
from litestar_mcp.agent import Agent, AgentRuntime, ModelClient, TurnRequest, discover_mcp_tools


async def run_agent_with_mcp_tools(model_client: ModelClient) -> str:
    """Discover tools across a ClientGroup and execute an Agent turn."""
    group = ClientGroup(
        {
            "ops": StreamableHTTPTransport(
                "https://ops.example.com/mcp",
                url_policy=OutboundURLPolicy(allowed_hosts=("ops.example.com",)),
            ),
        }
    )
    async with group:
        tools = await discover_mcp_tools(group, initialize=True)
        agent = Agent(
            name="ops_assistant",
            description="Inspects operational status via remote MCP tools.",
            instructions="Use discovered tools to answer operational questions accurately.",
            tools=tools,
        )
        runtime = AgentRuntime(target=agent, default_model=model_client)
        response = await runtime.run_turn(TurnRequest(user_message="Check service health."))
        return response.output
```

`discover_mcp_tools` preserves caller ownership of the transport or `ClientGroup` (never closing it, because returned `Tool` callables invoke `client.call_tool(...)` on later turns), preserves full `inputSchema`, `outputSchema`, `annotations`, `title`, `icons`, and `_meta`, and excludes SEP-1865 app-only tools unless `include_app_only=True`.

For full API signatures, see [Multi-Transport MCP Clients & Client OAuth API](../reference/multi-transport-clients.md), [Server Composition, Transforms & OpenAPI Import](composition-and-openapi.md), [Protocol Bridges](../agents/protocol-bridges.md), and [Stdio, HTTP Bridge & Tool Spec](stdio-and-bridge.md).

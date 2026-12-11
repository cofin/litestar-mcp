---
title: Multi-Transport Clients & OAuth
---

# Multi-Transport Clients and OAuth

Call upstream MCP servers over Streamable HTTP, local subprocess stdio, or older two-endpoint SSE using one async client interface. Combine multiple servers with `ClientGroup` and automate client OAuth 2.1 login and token refresh with `OAuthClientProvider`.

```python
from litestar_mcp import OutboundURLPolicy, StreamableHTTPTransport


async def fetch_remote_tools() -> list[dict[str, object]]:
    """Connect to a remote Streamable HTTP MCP server and list its tools."""
    policy = OutboundURLPolicy(allowed_hosts=("mcp.example.com",))
    async with StreamableHTTPTransport(
        "https://mcp.example.com/mcp",
        url_policy=policy,
        headers={"X-Client-Env": "production"},
    ) as client:
        await client.initialize()
        return await client.list_tools()
```

--8<-- "tools/docs/includes/diagram-multi-transport-clients.html"

## Transports

Every client implements `MCPClientTransport` with async context management, automatic cursor pagination on list calls, and unified tool, resource, and prompt helpers:

| Client Class | Wire Transport | Default Version | Default Safeguards |
| :--- | :--- | :--- | :--- |
| `StreamableHTTPTransport` | Streamable HTTP (POST, SSE, GET, DELETE) | 2026-07-28 | Host allowlist, no redirects, auth or token callback |
| `StdioClientTransport` | Subprocess stdin and stdout JSON-RPC | 2025-11-25 | Command allowlist, env filter, no shell |
| `LegacySSEClientTransport` | Older GET SSE plus announced POST endpoint | 2025-03-26 | Same-origin endpoint check, host allowlist, no redirects |
| `ClientGroup` | Aggregator over named child transports | First child | Prefixed namespaces, collision checks, atomic startup |

### Streamable HTTP

Streamable HTTP defaults to stateless 2026-07-28. Pass `protocol_version="2025-11-25"` (or 2025-06-18 / 2025-03-26) for session-aware servers; the client tracks its session ID and sends DELETE teardown on exit.

For in-memory tests against a local Litestar app, pass `transport=ASGIStreamingTransport(app)` instead of opening a socket.

### Subprocess Stdio

`StdioClientTransport` starts local MCP servers directly without a shell and blocks all commands until you allowlist them in `StdioServerCommandPolicy`:

```python
from litestar_mcp import StdioClientTransport
from litestar_mcp.mcp.transports import StdioServerCommandPolicy


async def run_local_stdio_tool() -> object:
    """Spawn an allowlisted local stdio MCP server and call a tool."""
    policy = StdioServerCommandPolicy(allowed_commands=("uvx",), request_timeout=30.0)
    async with StdioClientTransport(
        "uvx",
        args=("my-mcp-server", "--read-only"),
        env={"MCP_LOG_LEVEL": "warning"},
        policy=policy,
    ) as client:
        await client.initialize()
        return await client.call_tool("status", {})
```

By default, child processes inherit only standard base environment variables (PATH, HOME, LANG, LC_ALL, and TMPDIR), and frame sizes stay capped at 16 MiB.

### Legacy SSE

Use `LegacySSEClientTransport` for older MCP servers exposing a GET SSE stream alongside a server-announced POST URL. Both URLs must pass the outbound URL policy, and cross-origin announced endpoints are blocked unless explicitly permitted.

## Config Files and ClientGroup

Parse standard mcpServers JSON files into validated transports with `load_mcp_servers_config` and `load_client_group`. `MCPClientConfigPolicy` disables HTTP, SSE, and stdio by default until you opt in:

```python
from pathlib import Path

from litestar_mcp import MCPClientConfigPolicy, OutboundURLPolicy, load_client_group
from litestar_mcp.mcp.transports import StdioServerCommandPolicy

config_policy = MCPClientConfigPolicy(
    allow_http=True,
    allow_stdio=True,
    url_policy=OutboundURLPolicy(allowed_hosts=("mcp.example.com",)),
    stdio_policy=StdioServerCommandPolicy(allowed_commands=("uvx",)),
)

group = load_client_group(Path("mcp_servers.json"), policy=config_policy)
```

You can also compose transports directly in Python with `ClientGroup`:

```python
from litestar_mcp import ClientGroup, OutboundURLPolicy, StdioClientTransport, StreamableHTTPTransport
from litestar_mcp.mcp.transports import StdioServerCommandPolicy


async def query_multi_server_group() -> tuple[list[dict[str, object]], object]:
    """Aggregate HTTP and stdio servers behind one ClientGroup."""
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

A client group opens all child servers together and rolls back already-opened children if one fails. It prefixes tools and prompts with each server name, namespaces resource URIs reversibly, and raises an error on name collisions.

## Host Allowlists and OAuth

All HTTP and SSE clients enforce `OutboundURLPolicy`, which blocks private networks, redirects, and unlisted hosts by default. Always pass `allowed_hosts` matching the upstream hostnames your app expects to contact.

Pass `OAuthClientProvider` as the auth parameter on HTTP or legacy SSE transports to automate OAuth 2.1 login and token refresh:

```python
from litestar.stores.memory import MemoryStore

from litestar_mcp import OAuthClientConfig, OAuthClientProvider, OutboundURLPolicy, StreamableHTTPTransport


async def handle_browser_redirect(authorization_url: str) -> str:
    """Open the consent URL in a browser and return the callback URL."""
    raise NotImplementedError(f"Open {authorization_url} and return the callback URL")


async def connect_with_oauth() -> list[dict[str, object]]:
    """Call an OAuth-protected MCP server with store-backed token persistence."""
    oauth = OAuthClientProvider(
        OAuthClientConfig(
            redirect_uri="http://127.0.0.1:8765/callback",
            client_name="workspace-agent",
            scopes=("mcp:tools",),
        ),
        storage=MemoryStore(),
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

The OAuth provider handles metadata discovery, PKCE S256, dynamic or static client registration, proactive token refresh, and single retries on HTTP 401 or scope step-up 403 responses. Pass any Litestar store such as `RedisStore` to `storage` so tokens survive restarts and share across workers.

## Agents and Proxies

Every transport and client group plugs directly into `create_proxy` (see [Proxies and OpenAPI Import](proxies-and-openapi.md)) and into agent tool discovery. See [Protocol Bridges](../agents/protocol-bridges.md) for wiring remote MCP tools into local agents.

## Next Steps

- [Multi-Transport Clients and OAuth Reference](../reference/multi-transport-clients.md): Full transport, config loader, client group, and OAuth provider APIs.
- [OAuth 2.1 Server Security](../security/oauth.md): Configure server-side OAuth verification for your own Litestar MCP app.
- [Stdio and HTTP Bridge](stdio-and-bridge.md): Run your own Litestar app as a local stdio server.

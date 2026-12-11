---
title: Stdio & HTTP Bridge
---

# Stdio and HTTP Bridge

Run your Litestar app directly over local stdio with `litestar mcp stdio` when a desktop host spawns your server in process. Use `litestar mcp bridge` when a stdio-only host needs to reach a remote or containerized HTTP deployment.

```bash
litestar --app my_app:app mcp stdio
litestar --app my_app:app mcp bridge --base-url https://api.example.com --bearer-env MCP_API_TOKEN
```

## Desktop Hosts

Avoid hand-editing desktop JSON config files unless you need custom wrappers. Run `litestar mcp install` to register your app in Claude Desktop, Claude Code, Cursor, Gemini CLI, or Antigravity with automatic backups:

```bash
litestar --app my_app:app mcp install claude-desktop --dry-run
litestar --app my_app:app mcp install claude-code --mode bridge --base-url https://api.example.com
```

See [Local Dev and Testing](../getting-started/dev-and-testing.md) for dev-server, inspector, and host installation workflows.

## In-Process Stdio

The stdio command boots your Litestar lifespan without opening a TCP port and exchanges newline-delimited JSON-RPC frames over stdin and stdout. Any `print()` output from app code redirects to stderr so stdout stays valid for protocol frames.

You can also start the stdio loop from Python with `run_stdio`, `run_stdio_async`, or standalone `MCP.run(transport="stdio")`. Pass an `MCPStdioContext` to populate caller identity and state on each in-memory request:

```python
from litestar import Litestar, get

from litestar_mcp import LitestarMCP, MCPStdioContext
from litestar_mcp.mcp.stdio import run_stdio_async


@get("/health", mcp_tool="health_check")
async def health_check() -> dict[str, str]:
    """Return service health status."""
    return {"status": "ok"}


app = Litestar(route_handlers=[health_check], plugins=[LitestarMCP()])


async def serve_stdio() -> None:
    """Run the Litestar MCP app over stdio with pre-populated caller context."""
    stdio_context = MCPStdioContext(
        client_id="local-desktop",
        owner_id="user:local-dev",
        user={"id": "local-dev", "roles": ["admin"]},
        auth={"sub": "local-dev"},
        state={"workspace": "default"},
    )
    await run_stdio_async(app, stdio_context=stdio_context)
```

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `client_id` | stdio | Client identifier recorded on each incoming request. |
| `owner_id` | None | Owner identifier used to scope background MCP Tasks over stdio. |
| `user` | None | Pre-populated user object when no auth middleware sets one. |
| `auth` | None | Pre-populated auth context passed into guards and routes. |
| `session` / `state` | None | Optional session and state mappings copied onto each request. |

## HTTP-to-Stdio Bridge

When your server already runs over HTTP, the bridge command reads stdio frames locally and forwards them to the remote MCP endpoint. It inspects your app's `base_path` automatically so `--base-url` targets the right path:

```python title="bridge_custom_base_path.py"
--8<-- "docs/examples/snippets/bridge_custom_base_path.py:example"
```

For the app above, running the bridge with default settings targets `http://127.0.0.1:8000/api/mcp` automatically. Pass `--endpoint` to point at any remote URL directly.

Both stdio and bridge accept `--header` for static headers, `--bearer-env` to read a token from an environment variable, and `--bearer-cmd` to fetch a fresh token on demand.

The bridge adapts automatically to both stateless 2026-07-28 hosts and session-aware 2025 hosts, forwarding session IDs, background SSE notifications, and shutdown teardown. See [Discovery and Streamable HTTP](discovery.md) for protocol header and session details.

## Inspection and Export

Inspect configured skills and tools or export your JSON tool catalog in CI without running an HTTP server:

```bash
litestar --app my_app:app mcp list-skills --tag ops
litestar --app my_app:app mcp export-tool-spec --output tools.json --indent 2 --strict-bounds
```

Passing `--strict-bounds` checks every tool, input property, and output field description against length limits (1000, 750, and 300 characters by default) and exits non-zero on violations. You can also call `validate_tool_descriptions` in pytest to enforce the same limits.

## Next Steps

- [CLI Reference](../reference/cli.md): Every flag and default for stdio, bridge, install, skill listing, and tool-spec export.
- [Local Dev and Testing](../getting-started/dev-and-testing.md): Live reload, MCP Inspector, and host config generation.
- [Multi-Transport Clients](multi-transport-client.md): Connect to remote stdio and HTTP servers from Python code.

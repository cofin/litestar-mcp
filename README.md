<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-inline-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-inline-light.svg">
    <img alt="Litestar MCP" src="docs/assets/banner-inline-light.svg" width="760">
  </picture>

  <p><strong>Turn Litestar routes into Model Context Protocol (MCP) tools, resources, and prompts for AI agents. Auth, guards, validation, and dependency injection keep working.</strong></p>

  <p>
    <a href="https://pypi.org/project/litestar-mcp/"><img alt="PyPI Version" src="https://img.shields.io/pypi/v/litestar-mcp?color=202235&labelColor=0b0d14"></a>
    <a href="https://pypi.org/project/litestar-mcp/"><img alt="Python Versions" src="https://img.shields.io/pypi/pyversions/litestar-mcp?color=202235&labelColor=0b0d14"></a>
    <a href="https://cofin.github.io/litestar-mcp/"><img alt="Documentation" src="https://img.shields.io/badge/docs-cofin.github.io%2Flitestar--mcp-DCB834?labelColor=0b0d14"></a>
    <a href="https://discord.gg/litestar"><img alt="Discord" src="https://img.shields.io/badge/discord-Litestar-5865F2?labelColor=0b0d14&logo=discord&logoColor=white"></a>
  </p>

</div>

`litestar-mcp` exposes existing Litestar route handlers over MCP without rewriting them. Every tool, resource, and prompt call dispatches through your Litestar app, so middleware, guards, validation, and dependency injection stay in one place.

## Install

```bash
pip install litestar-mcp "litestar[standard]"
```

## Quickstart

Save this app as `app.py`:

```python
from litestar import Litestar, get, post
from litestar.params import FromQuery
from litestar_mcp import LitestarMCP, MCPConfig


@post("/notes", mcp_tool="create_note")
async def create_note(title: FromQuery[str], content: FromQuery[str]) -> dict[str, str]:
    """Create a note and return its fields."""
    return {"title": title, "content": content}


@get("/config", mcp_resource="app_config")
async def get_config() -> dict[str, str]:
    """Return read-only runtime settings."""
    return {"environment": "development", "version": "1.0.0"}


app = Litestar(
    route_handlers=[create_note, get_config],
    plugins=[LitestarMCP(MCPConfig(name="Notes Service"))],
)
```

Start the server, then connect your client to `http://127.0.0.1:8000/mcp`:

```bash
uvicorn app:app --reload
```

You can also list discovered tools from the terminal without starting the server:

```bash
litestar --app app:app mcp list-tools
```

Run `litestar --app app:app mcp dev --inspector` to start the server with the MCP Inspector, or `litestar --app app:app mcp install claude-desktop --dry-run` to preview a desktop client config.

## What else it does

- [Standalone servers and stdio](https://cofin.github.io/litestar-mcp/learn/stdio-and-bridge/): Run dedicated MCP apps, local stdio servers, or an HTTP bridge.
- [UI, completions, and elicitation](https://cofin.github.io/litestar-mcp/learn/completions-and-elicitation/): Add argument completions, user prompts, and interactive views.
- [Composition, proxies, and OpenAPI import](https://cofin.github.io/litestar-mcp/learn/composition-and-transforms/): Group servers, rename or filter tools, proxy remote servers, and import OpenAPI specs.
- [Background tasks and durable workflows](https://cofin.github.io/litestar-mcp/queues/): Run long-running tool calls and multi-step jobs across worker replicas.
- [Agents, A2A, and ACP](https://cofin.github.io/litestar-mcp/agents/): Run guarded agent loops and expose Agent2Agent or Agent Client Protocol endpoints.
- [OAuth and observability](https://cofin.github.io/litestar-mcp/security/): Protect routes with OAuth 2.1, bearer tokens, scopes, and OpenTelemetry spans.

Optional extras are `a2a`, `acp`, `cli`, `google-genai`, `oauth`, `opentelemetry`, `queues`, and `all`; see the [installation guide](https://cofin.github.io/litestar-mcp/getting-started/installation/).

Supports Python 3.11+ with Litestar 2.25+ and Litestar 3. See the [contributing guide](https://cofin.github.io/litestar-mcp/reference/contributing/) to get involved, and [LICENSE](https://github.com/cofin/litestar-mcp/blob/main/LICENSE) for MIT License terms.

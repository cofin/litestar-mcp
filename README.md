<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-inline-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-inline-light.svg">
    <img alt="Litestar MCP" src="docs/assets/banner-inline-light.svg" width="760">
  </picture>

  <p><strong>Model Context Protocol (MCP), Multi-Agent Runtime, Durable DAG Workflows, and A2A 1.0 Interoperability for Litestar.</strong></p>

  <p>
    <a href="https://pypi.org/project/litestar-mcp/"><img alt="PyPI Version" src="https://img.shields.io/pypi/v/litestar-mcp?color=202235&labelColor=0b0d14"></a>
    <a href="https://pypi.org/project/litestar-mcp/"><img alt="Python Versions" src="https://img.shields.io/pypi/pyversions/litestar-mcp?color=202235&labelColor=0b0d14"></a>
    <a href="https://cofin.github.io/litestar-mcp/"><img alt="Documentation" src="https://img.shields.io/badge/docs-cofin.github.io%2Flitestar--mcp-DCB834?labelColor=0b0d14"></a>
    <a href="https://opensource.org/licenses/MIT"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-202235?labelColor=0b0d14"></a>
    <a href="https://discord.gg/litestar"><img alt="Discord" src="https://img.shields.io/badge/discord-Litestar-5865F2?labelColor=0b0d14&logo=discord&logoColor=white"></a>
  </p>

  <p>
    <a href="https://cofin.github.io/litestar-mcp/getting-started/">Getting Started</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/architecture/">Architecture &amp; Diagrams</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/learn/">MCP Core</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/queues/">Tasks, Queues &amp; Workflows</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/agents/">Agents &amp; Protocols</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/security/">Security</a>
    &middot;
    <a href="https://cofin.github.io/litestar-mcp/reference/">API Reference</a>
  </p>
</div>


## Overview

`litestar-mcp` turns Litestar routes into Model Context Protocol tools, resources, and prompts. Every tool and prompt call runs inside Litestar's ASGI pipeline, so authentication, guards, dependency injection, and validation stay in one place. You can also build standalone MCP servers, multi-agent runtimes, background task workflows, and agent protocol endpoints in the same app.


## Installation

Install the core package with `uv` or `pip`:

```bash
uv add litestar-mcp
```

```bash
pip install litestar-mcp
```

### Optional Extras

Enable optional integrations only when your app needs them:

| Extra | Purpose |
| :--- | :--- |
| `a2a` | Agent2Agent server plugin, REST bindings, and agent bridges |
| `acp` | Agent Client Protocol server, client, stdio runner, and WebSocket bridge |
| `google-genai` | Google GenAI model adapter for the agent runtime |
| `oauth` | OAuth 2.1 JWT verification and authorization proxy helpers |
| `opentelemetry` | OpenTelemetry tracing spans for MCP calls and agent turns |
| `queues` | Distributed MCP tasks, durable workflows, and queued agent turns |
| `all` | Every optional extra listed above |


## Quickstart

Mark any Litestar route with `mcp_tool` or `mcp_resource` and add `LitestarMCP` to your plugins list:

```python
from litestar import Litestar, get, post
from litestar_mcp import LitestarMCP, MCPConfig


@post("/notes", mcp_tool="create_note")
async def create_note(title: str, content: str) -> dict[str, str]:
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

Start the local server with the inspector or check discovered tools from your terminal:

```bash
litestar --app app:app mcp dev --inspector
litestar --app app:app mcp list-tools
```


## Capabilities

Full guides, interactive diagrams, and API reference live at [cofin.github.io/litestar-mcp](https://cofin.github.io/litestar-mcp/):

| Area | What You Get | Guide |
| :--- | :--- | :--- |
| **MCP Servers** | Expose Litestar routes or build standalone servers with tools, resources, prompts, and skills | [MCP Core](https://cofin.github.io/litestar-mcp/learn/) |
| **Interactive Tools & UI** | Argument completions, user elicitation, interactive UI views, and AI Studio export | [Interactive & UI](https://cofin.github.io/litestar-mcp/learn/completions-and-elicitation/) |
| **Composition & Gateways** | Layer providers, rename or filter tools, proxy remote servers, and import OpenAPI specs | [Composition & Transforms](https://cofin.github.io/litestar-mcp/learn/composition-and-transforms/) |
| **Transports & Clients** | Streamable HTTP, in-process stdio, HTTP bridge, CLI inspection, and async MCP clients | [Transports & Discovery](https://cofin.github.io/litestar-mcp/learn/discovery/) |
| **Tasks & Workflows** | Long-running background MCP tasks, multi-step durable workflows, and queued agent turns | [Tasks, Queues & Workflows](https://cofin.github.io/litestar-mcp/queues/) |
| **Agents & Protocols** | Guarded multi-agent runtime, handoffs, session streaming, A2A endpoints, and ACP support | [Agents & Protocols](https://cofin.github.io/litestar-mcp/agents/) |
| **Security & Operations** | OAuth 2.1 resource server, authentication middleware, scopes, tracing, and multi-replica deployment | [Security & Operations](https://cofin.github.io/litestar-mcp/security/) |


## Contributing & License

Contributions are welcome; see the [Contributing Guide](https://cofin.github.io/litestar-mcp/reference/contributing/) for setup, testing, and linting commands. Licensed under the MIT License; see [LICENSE](LICENSE) for full terms.

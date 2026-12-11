---
title: Protocol Bridges
---

# Protocol Bridges

Bridge helpers connect Litestar MCP routes, remote MCP servers, local agents, and A2A 1.0 endpoints without duplicating handlers or schemas. You can turn marked routes into agent tools, publish an agent over MCP, or expose an agent runtime over A2A in one app.

```python title="protocol_bridges.py"
--8<-- "docs/examples/snippets/protocol_bridges.py:example"
```

--8<-- "tools/docs/includes/diagram-agent-runtime-and-bridges.html"

---

## Available Bridges

Each adapter in `litestar_mcp.agent` converts between two surfaces while preserving tool schemas and caller context:

| Bridge Helper | Input | Output | What It Does |
| :--- | :--- | :--- | :--- |
| `agent_to_mcp` | Agent or group | `LitestarMCP` plugin | Publishes an agent's tools and skills over MCP while skipping handoff tools |
| `mcp_to_tools` | Local plugin or MCP client | List of tools | Wraps model-visible MCP tools as callable agent tools |
| `discover_mcp_tools` | Remote HTTP client or URL | List of tools | Lists remote Streamable HTTP tools and wraps them for an agent |
| `agent_to_a2a` | Agent or group plus runtime | `LitestarA2A` plugin | Generates an A2A Agent Card and wraps the runtime as an executor |

For editor and terminal integrations, `litestar_mcp.agent.bridges.acp` also provides `agent_to_acp`, `acp_to_tools`, and `acp_to_a2a`. See [Agent Client Protocol](acp.md) for examples.

---

## Exposing Agents over MCP

Call `agent_to_mcp(agent_or_group, path="/mcp")` to turn an agent or group into a `LitestarMCP` plugin. It collects every attached skill controller and tool across the coordinator and specialists while omitting internal transfer tools.

To expose a full multi-turn conversation as one MCP tool instead of individual tools, wrap `run_turn` with `@tool`:

```python title="runtime_tool.py"
from typing import Any
from litestar_mcp import tool
from litestar_mcp.agent import AgentRuntime, TurnRequest
from litestar_mcp.core.context import ToolContext


def runtime_as_mcp_tool(runtime: AgentRuntime, *, name: str = "ask_agent") -> Any:
    """Wrap an agent runtime as one callable MCP tool."""

    @tool(name=name, description="Run one multi-turn agent request.")
    async def invoke_agent(prompt: str, ctx: ToolContext, session_id: str | None = None) -> dict[str, str]:
        """Run a turn with caller context and return summary fields."""
        response = await runtime.run_turn(
            TurnRequest(user_message=prompt, session_id=session_id, context=ctx)
        )
        return {
            "session_id": response.session_id,
            "turn_id": response.turn_id,
            "agent_name": response.agent_name,
            "output": response.output,
        }

    return invoke_agent
```

---

## Calling MCP Tools

Passing a `LitestarMCP` plugin to `mcp_to_tools` converts local tools and marked route handlers into agent tools. It respects `should_include_handler` tag and operation filters so hidden routes stay excluded.

Both `mcp_to_tools` and `discover_mcp_tools` check tool UI `visibility` metadata before exposing tools to a model. By default (`include_app_only=False`), UI-only callback tools stay hidden unless you opt in with `include_app_only=True`.

Once the plugin is attached to an app, bridged local tools dispatch through `execute_tool`. That internal call builds an ASGI scope carrying the caller's user, auth, tenant, and session state, so Litestar guards, providers, and Dishka containers run the same way they do over HTTP.

To load tools from an external Streamable HTTP server, pass an `MCPStreamableHTTPClient` to `discover_mcp_tools`:

```python title="remote_tools.py"
import httpx2
from litestar_mcp.mcp.client import MCPStreamableHTTPClient
from litestar_mcp.agent import Agent, discover_mcp_tools


async def build_remote_agent(http_client: httpx2.AsyncClient) -> Agent:
    """Discover remote MCP tools over HTTP and attach them to an agent."""
    mcp_client = MCPStreamableHTTPClient(
        endpoint="https://mcp.internal.example.com/mcp",
        client=http_client,
    )
    remote_tools = await discover_mcp_tools(mcp_client)
    return Agent(
        name="ops_assistant",
        description="Runs operational queries against remote MCP services.",
        instructions="Use the discovered tools to inspect service health.",
        tools=remote_tools,
    )
```

Local and remote calls both normalize responses through `litestar_mcp.mcp.content`, preferring structured content when available. Failed tool calls raise `litestar_mcp.mcp.executor.MCPToolErrorResult` so the runtime records structured tool errors for the model.

---

## Exposing Agents over A2A

With `litestar-mcp[a2a]` installed, `agent_to_a2a` turns an agent or group into a `LitestarA2A` plugin. It converts attached skill controllers into A2A card skills and mounts both JSON-RPC and HTTP+JSON endpoints.

Incoming A2A requests bind the session ID to the A2A conversation context ID under the caller's owner key. Multi-turn A2A calls that share a context ID automatically continue the same isolated session transcript.

See [A2A, Bridges & Transports API](../reference/a2a-and-bridges.md) for all bridge parameters and return types.

---
title: Local Dev & Testing
---

# Local Dev and Testing

Litestar MCP ships CLI commands for running a live-reload dev server, inspecting schemas offline, registering desktop hosts, and writing fast pytest checks.

---

## Dev Server

Start your app with live reload and launch the interactive MCP Inspector in one command:

```bash
litestar --app app:app mcp dev --inspector
```

By default the server binds to localhost port 8000, enables reload, and picks an installed ASGI runner (Uvicorn or Granian). Pass flags to adjust host, port, or runner:

```bash
litestar --app app:app mcp dev --host 0.0.0.0 --port 9000 --server granian
litestar --app app:app mcp dev --inspector --dry-run
```

Pass `--no-reload` to turn off file watching or `--dry-run` to print the commands without starting any process.

---

## Inspect and Validate

Inspect every tool, resource, prompt, skill, and completion registered on your app without starting an HTTP server:

```bash
litestar --app app:app mcp inspect
litestar --app app:app mcp inspect --json
```

For quick checks during development, list discovered primitives directly from the terminal:

```bash
litestar --app app:app mcp list-tools
litestar --app app:app mcp list-resources
litestar --app app:app mcp list-skills
```

Run schema and readiness checks in CI, or export your tool catalog as JSON to diff contracts across pull requests:

```bash
litestar --app app:app mcp validate --strict --require-annotations
litestar --app app:app mcp export-tool-spec -o tools.json --strict-bounds
```

---

## Desktop Hosts

Register your app in a local host config file with `litestar mcp install`. Supported targets are claude-code, claude-desktop, cursor, gemini-cli, and antigravity.

Preview the generated config first with `--dry-run`, then write it when the output looks right:

```bash
litestar --app app:app mcp install claude-desktop --dry-run
litestar --app app:app mcp install claude-code --scope project --runner uv
litestar --app app:app mcp install cursor --mode http --endpoint http://127.0.0.1:8000/mcp
```

By default the installer writes a stdio entry and saves a backup before changing an existing file. Pass `--mode bridge` to proxy stdio calls to a running HTTP server, or `--mode http` for hosts that connect over HTTP.

---

## Pytest Helpers

### MCP Tools

Use Litestar's `create_test_client` with the request helpers to call `/mcp` in memory without opening a socket:

```python title="test_mcp_tools.py"
from litestar import post
from litestar.params import FromQuery
from litestar.testing import create_test_client
from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.mcp.client import mcp_request_headers, prepare_mcp_request


@post("/notes", mcp_tool="create_note")
async def create_note(title: FromQuery[str], content: FromQuery[str]) -> dict[str, str]:
    """Create a note and return its fields."""
    return {"title": title, "content": content}


def test_create_note_tool() -> None:
    with create_test_client(route_handlers=[create_note], plugins=[LitestarMCP(MCPConfig(name="Notes"))]) as client:
        payload = prepare_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "create_note", "arguments": {"title": "Roadmap", "content": "Ship docs"}},
            }
        )
        response = client.post("/mcp", json=payload, headers=mcp_request_headers(payload))
        assert response.status_code == 200
        assert "Roadmap" in response.json()["result"]["content"][0]["text"]
```

### Offline Agents

Use `MockModelClient` to script model responses and tool calls without network requests or API keys:

```python title="test_agent.py"
import pytest
from litestar_mcp import tool
from litestar_mcp.agent import Agent, AgentRuntime, MockModelClient, ModelDelta, TurnRequest


@tool
def lookup_order(order_id: str) -> dict[str, str]:
    """Look up order status by ID."""
    return {"order_id": order_id, "status": "shipped"}


@pytest.mark.anyio
async def test_support_agent_calls_tool() -> None:
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="lookup_order", call_id="c1", arguments={"order_id": "A-42"})],
            [ModelDelta(event_type="delta", text="Order A-42 has shipped.")],
        ]
    )
    agent = Agent(name="support", description="Order support.", tools=[lookup_order], model=model)
    runtime = AgentRuntime(agent, default_model=model)
    result = await runtime.run_turn(TurnRequest(user_message="Where is order A-42?"))
    assert "shipped" in result.output
```

---

## Next Steps

- [CLI Reference](../reference/cli.md): Full flag reference for every MCP subcommand.
- [Stdio & HTTP Bridge](../learn/stdio-and-bridge.md): Pass custom headers and bearer tokens when connecting desktop clients.
- [Agent Runtime & Turn Budgets](../agents/runtime-and-budgets.md): Configure turn limits, streaming sessions, and live model clients.

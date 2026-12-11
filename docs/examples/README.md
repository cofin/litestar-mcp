---
orphan: true
---

# Litestar MCP Examples

This directory contains runnable examples showing how to expose Litestar routes, skills, agents, and A2A services with Litestar MCP.

---

## Included Examples

- **hello_world**: Minimal plugin setup with regular routes and the built-in OpenAPI MCP resource.
- **task_manager**: Multi-route task API with CRUD tools and read-only schema resources.
- **skills_dynamic**: Static and request-aware Agent Skills composed with custom skill sources.
- **agent**: Multi-turn agent runtime and tool execution examples.
- **a2a_application**: Authenticated Agent2Agent server with `LitestarA2A` (requires the a2a extra).
- **acp**: Agent Client Protocol server and bridge examples (requires the acp extra).
- **notes**: Ten-variant Notes reference app comparing Advanced Alchemy and SQLSpec across DI and auth modes.

---

## Install Dependencies

Install `litestar-mcp` and Uvicorn with `uv` or `pip`:

```bash
uv add litestar-mcp uvicorn
```

```bash
pip install litestar-mcp uvicorn
```

---

## Running an Example

Each example folder includes a runnable `main.py` and a short README. Start with the minimal hello-world app:

```bash
cd docs/examples/hello_world/
uv run python main.py
```

For the A2A example, enable the a2a extra when launching:

```bash
uv run --extra a2a --with granian granian --interface asgi docs.examples.a2a_application.main:app
```

---

## Marking Routes for MCP

Pass `mcp_tool` or `mcp_resource` directly on your Litestar route decorators and register `LitestarMCP`:

```python
from litestar import Litestar, get
from litestar_mcp import LitestarMCP, MCPConfig


@get("/users", mcp_tool="list_users")
async def get_users() -> list[dict[str, object]]:
    """List users via HTTP and MCP."""
    return [{"id": 1, "name": "Alice"}]


@get("/users/schema", mcp_resource="user_schema")
async def get_user_schema() -> dict[str, object]:
    """Return user schema metadata."""
    return {"type": "object", "properties": {}}


@get("/health")
async def health_check() -> dict[str, str]:
    """Regular route not exposed to MCP."""
    return {"status": "ok"}


app = Litestar(
    route_handlers=[get_users, get_user_schema, health_check],
    plugins=[LitestarMCP(MCPConfig(name="Example App", base_path="/mcp"))],
)
```

---

## Troubleshooting

- **Import errors**: Confirm `litestar-mcp` and any needed extras are installed in your active environment.
- **Missing MCP routes**: Check that `LitestarMCP` is included in your app plugins list.
- **Missing tools**: Verify the route decorator carries `mcp_tool` or `mcp_resource`, then check discovery with `litestar mcp list-tools`.

---

## Next Steps

See the repository [README](https://github.com/cofin/litestar-mcp#readme) or the published docs at [cofin.github.io/litestar-mcp](https://cofin.github.io/litestar-mcp/) for full guides and API reference.

---
orphan: true
---

# Hello World Example

This minimal example attaches Litestar MCP to a two-route Litestar app and exposes its OpenAPI schema as an MCP resource. The `main.py` script runs the server, and `test_hello_world.py` verifies it with pytest.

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

## Run the Example

Start the application from this directory:

```bash
uv run python main.py
```

The HTTP routes listen on localhost port 8000, and the MCP endpoint listens at `/mcp`.

---

## Verify Endpoints and MCP Resources

Check the regular HTTP routes with curl:

```bash
curl http://127.0.0.1:8000/
curl http://127.0.0.1:8000/status
```

### OpenAPI Resource

Every Litestar MCP app exposes its live OpenAPI specification at `litestar://openapi`. Inspect the discovered resources or launch the interactive inspector from the CLI:

```bash
litestar --app main:app mcp list-resources
litestar --app main:app mcp dev --inspector
```

---

## Expose Your Own Routes

This starter leaves its routes unmarked so you can see the baseline setup. Add `mcp_tool` or `mcp_resource` to expose handlers as MCP primitives:

```python
from litestar import Litestar, get
from litestar_mcp import LitestarMCP


@get("/data", mcp_tool="get_data")
async def get_data(query: str) -> dict[str, object]:
    """Fetch matching records for a query."""
    return {"query": query, "results": []}


@get("/info", mcp_resource="api_info")
async def get_info() -> dict[str, object]:
    """Return read-only API metadata."""
    return {"name": "Hello World", "version": "1.0.0"}


app = Litestar(route_handlers=[get_data, get_info], plugins=[LitestarMCP()])
```

---

## Next Steps

See the [Examples Overview](../README.md) for more complete apps, or follow the [5-Minute Quickstart](../../getting-started/quickstart.md).

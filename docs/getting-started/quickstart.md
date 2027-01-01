---
title: 5-Minute Quickstart
---

# Five-Minute Quickstart

This guide adds MCP support to a Litestar app in under five minutes. You will mark one tool and one resource, launch the local dev server, and call your tool from the terminal.

---

## Install Dependencies

Install `litestar-mcp` and `litestar[standard]` to serve the app and run the CLI locally:

=== "uv"

    ```bash
    uv add litestar-mcp "litestar[standard]"
    ```

=== "pip"

    ```bash
    pip install litestar-mcp "litestar[standard]"
    ```

=== "pdm"

    ```bash
    pdm add litestar-mcp "litestar[standard]"
    ```

=== "poetry"

    ```bash
    poetry add litestar-mcp "litestar[standard]"
    ```

---

## Create Your App

Pass `mcp_tool` or `mcp_resource` to any Litestar route decorator and register `LitestarMCP` in `plugins`. Your routes keep serving regular HTTP traffic while also appearing on `/mcp`.

Save this two-route app as `app.py`:

```python title="app.py"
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
    plugins=[LitestarMCP(MCPConfig(name="Notes Quickstart"))],
)
```

Litestar 3 requires explicit parameter markers (`FromPath`, `FromQuery`, `JSONBody`, `NamedDependency`, or `TypeDependency`) on route handlers; adding them now keeps handlers working across both Litestar 2.25+ and Litestar 3.

---

## Start the Server

Launch the live-reload development server with the interactive MCP Inspector attached:

```bash
litestar --app app:app mcp dev --inspector
```

If you prefer running the ASGI server without the inspector, start Uvicorn directly:

```bash
uvicorn app:app --reload
```

Your HTTP routes listen on `http://127.0.0.1:8000`, and the MCP endpoint listens on `http://127.0.0.1:8000/mcp`.

---

## Verify Your Tools

Check that your marked routes are discovered without booting an HTTP client:

```bash
litestar --app app:app mcp list-tools
```

Run your `create_note` tool once from the terminal to confirm arguments and output:

```bash
litestar --app app:app mcp run create_note --title "Roadmap" --content "Ship docs"
```

The command executes the route through Litestar and prints the JSON response:

```json
{
  "title": "Roadmap",
  "content": "Ship docs"
}
```

---

## Next Steps

- [Local Dev & Testing](dev-and-testing.md): Validate schemas, register desktop hosts with `litestar mcp install`, and test tools in pytest.
- [Tools & Annotations](../learn/tools.md): Add typed output schemas, structured responses, annotations, and binary results.
- [Streamable HTTP & Discovery](../learn/discovery.md): Understand protocol negotiation, sessions, subscriptions, and raw HTTP calls.
- [Standalone MCP App](standalone.md): Build a dedicated server with decorators when you do not need a full REST API.

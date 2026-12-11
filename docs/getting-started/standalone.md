---
title: Standalone MCP Application
---

# Standalone MCP Application

Use the `MCP` class when your app exists to serve MCP tools, resources, prompts, and skills. It wraps Litestar behind concise decorators while keeping the full framework available when you need it.

---

## Basic Setup

Create a server instance with a name and decorate functions with `@mcp.tool()`. Function signatures and type annotations compile into tool input schemas for MCP clients:

```python title="standalone_minimal.py"
--8<-- "docs/examples/snippets/standalone_minimal.py:example"
```

---

## Resources and Prompts

Register read-only data URIs or URI templates as resources, and reusable message templates as prompts:

=== "Resources"

    ```python title="standalone_resource.py"
    --8<-- "docs/examples/snippets/standalone_resource.py:example"
    ```

=== "Prompts"

    ```python title="standalone_prompt.py"
    --8<-- "docs/examples/snippets/standalone_prompt.py:example"
    ```

---

## Dependencies and Options

Every tool, resource, and prompt decorator accepts standard Litestar route options such as dependencies, guards, tags, and `sync_to_thread`. Because `name` sets the MCP identifier, pass `route_name` when you want a separate Litestar route name:

```python title="standalone_dependencies.py"
--8<-- "docs/examples/snippets/standalone_dependencies.py:example"
```

---

## Accessing the Litestar App

Access `mcp.app` to get the underlying Litestar application once all decorators are registered. You can also forward Litestar constructor options such as plugins, middleware, guards, and stores directly when creating the server:

=== "Accessing the App"

    ```python title="standalone_app.py"
    --8<-- "docs/examples/snippets/standalone_app.py:example"
    ```

=== "Forwarding Plugins"

    ```python title="standalone_custom.py"
    --8<-- "docs/examples/snippets/standalone_custom.py:example"
    ```

---

## Running the Server

Calling `mcp.run()` starts the Streamable HTTP endpoint at `/mcp`. Expose `app = mcp.app` at module top level so CLI commands and ASGI workers can import it:

```python title="standalone_run.py"
--8<-- "docs/examples/snippets/standalone_run.py:example"
```

Pass `transport="stdio"` to serve local desktop hosts over standard input and output. Stdio enters the Litestar lifespan so database pools, stores, and dependency containers start in the same order as HTTP deployments.

Because stdio requests carry no HTTP headers, pass caller identity with `MCPStdioContext`:

```python title="standalone_run_stdio.py"
--8<-- "docs/examples/snippets/standalone_run_stdio.py:example"
```

| Field | Purpose |
| :--- | :--- |
| `user` | Authenticated user object read by route guards and tools |
| `auth` | Authentication claims dictionary or token payload |
| `owner_id` | Explicit owner ID for tasks and sessions |
| `session` | Application session dictionary for the request |
| `state` | Per-request state dictionary merged into the request |

See [Stdio & HTTP Bridge](../learn/stdio-and-bridge.md) for full stdio options, bearer token flags, and remote bridging.

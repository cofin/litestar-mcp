---
title: Marking Routes & Decorators
---

# Marking Routes and Decorators

Expose existing Litestar routes over MCP by adding keyword arguments to route decorators or stacking dedicated MCP decorators. Discovery runs once during app startup.

## Route Options vs Decorators

Litestar forwards unknown keyword arguments on route decorators into handler options automatically. Passing `mcp_tool=True` or a custom name string is the shortest way to expose an endpoint.

Use the `@mcp_tool`, `@mcp_resource`, and `@mcp_prompt` decorators when you want editor autocompletion for schemas, annotations, titles, icons, or task settings.

=== "Route Kwargs"

    ```python title="marking_tools.py"
    --8<-- "docs/examples/snippets/marking_tools.py:example"
    ```

=== "Decorator"

    ```python title="marking_decorator.py"
    --8<-- "docs/examples/snippets/marking_decorator.py:example"
    ```

Both styles register the same catalog entry. When both set the same field on one handler, route options take precedence.

You can stack tool, resource, and prompt decorators on one route handler. Each role keeps its own title, description, icons, and metadata.

## Resources and Prompts

Pass `mcp_resource=True` or a name string to publish a read-only route as a resource:

```python title="marking_resources.py"
--8<-- "docs/examples/snippets/marking_resources.py:example"
```

Tag a route with `mcp_prompt=True` to expose it over HTTP and MCP, or decorate a plain function with `@mcp_prompt` and pass it to `LitestarMCP`:

```python title="marking_prompts.py"
--8<-- "docs/examples/snippets/marking_prompts.py:example"
```

## Route Option Keys

Every option key can be renamed through `MCPOptKeys` if another plugin uses the same name. These six keys cover most apps:

| Option Key | Applies To | Purpose |
| :--- | :--- | :--- |
| `mcp_tool` | Tools | Expose a route as a tool. Pass `True` or a custom name string. |
| `mcp_resource` | Resources | Expose a route as a resource. Pass `True` or a custom name string. |
| `mcp_prompt` | Prompts | Expose a route as a prompt. Pass `True` or a custom name string. |
| `mcp_description` | Tools | Override the tool description shown to models. |
| `mcp_read_only` | Tools | Shorthand to set the read-only annotation hint. |
| `mcp_task` | Tools | Set background task mode to `"optional"`, `"required"`, or `"forbidden"`. |

See the [Plugin and Configuration Reference](../reference/plugin-and-config.md) for all `MCPOptKeys` attributes, including titles, icons, custom metadata, URI templates, and queue overrides.

## Description Resolution

Model-facing descriptions resolve in a predictable order from most specific to fallback:

1. Kind-specific route option (`mcp_description`, `mcp_resource_description`, or `mcp_prompt_description`).
2. Decorator description passed to `@mcp_tool`, `@mcp_resource`, or `@mcp_prompt`.
3. Litestar route OpenAPI description or summary.
4. The handler's docstring summary, with parameter and return blocks removed automatically.
5. A default fallback using the primitive name.

Parameter blocks are stripped from top-level summaries so injected server dependencies do not leak into tool descriptions. Descriptions for client-facing arguments still populate the generated JSON Schema properties.

## Shared Dependency Injection

Every MCP call runs through an in-memory Litestar ASGI request. Your existing dependency providers work identically across HTTP, stdio, and background queue workers.

Schema generation hides internal dependencies such as Litestar `Provide`, `Request`, `State`, `ToolContext`, and Dishka injected types from the advertised input schema. Client-facing path, query, header, and body arguments remain visible.

```python title="marking_dependencies.py"
--8<-- "docs/examples/snippets/marking_dependencies.py:example"
```

## Next Steps

- [Tools and Annotations](tools.md): Configure structured outputs, HTTP verb hints, and binary responses.
- [Resources and URI Templates](resources.md): Serve custom URI schemes, templates, and binary files.
- [Prompts and Prompt Controllers](prompts.md): Group prompt suites with shared instructions and guards.

---
title: Generative UI & AI Studio
---

# Generative UI and AI Studio

Build declarative UI surfaces once with `UISurface` and serve them to both A2UI v1.0 hosts and MCP App iframe hosts. You can also export any Litestar MCP app into a ready-to-run Google AI Studio Build web project.

```python title="a2ui_dual_surface.py"
--8<-- "docs/examples/snippets/a2ui_dual_surface.py:example"
```

`register_dual_ui_surface` registers both the JSON A2UI resource and the compiled HTML UI resource, then returns the combined metadata dict for your tool decorator.

--8<-- "tools/docs/includes/diagram-generative-ui-surfaces.html"

## Dual UI Surfaces

Compose declarative layouts from typed components such as cards, columns, rows, text, buttons, inputs, forms, tables, and charts. Bind fields with `DataBinding` and trigger follow-up calls with `CallMcpToolAction` or `EventAction`.

When a tool returns structured output tied to a surface ID, hosts hydrate the UI data model directly from `structuredContent` without a second round trip. Inside a tool handler, inject `mcp_context: NamedDependency[MCPRequestContext]` (or `ctx: MCPRequestContext` on `@tool` functions) to inspect client UI capabilities and synced renderer data models so responses adapt to what the host supports.

## A2UI Callbacks

By default, the plugin advertises A2UI automatically whenever you register an A2UI resource, A2UI tool metadata, or reserved callbacks. Pass `MCPConfig(a2ui=A2UIConfig(...))` to configure callbacks, or pass False to disable advertisement:

```python
from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.mcp.ui import A2UIConfig

plugin = LitestarMCP(
    MCPConfig(
        a2ui=A2UIConfig(
            enabled=True,
            accepts_inline_catalogs=False,
        )
    )
)
```

`A2UIConfig` registers four optional app-only interactive callbacks when supplied:

| Reserved Tool | Callback Field | Purpose |
| :--- | :--- | :--- |
| `a2ui_action` | `action_handler` | Handles button clicks and form actions sent from an A2UI surface. |
| `a2ui_error` | `error_handler` | Receives client-side rendering or validation error reports. |
| `a2ui_call_function` | `call_function_handler` | Calls a host-backed renderer function from the server. |
| `a2ui_function_response` | `function_response_handler` | Delivers the return value or error from a renderer function call. |

These reserved tools are hidden from standard tool listings when `filter_app_only_tools=True` and require UI client capabilities when invoked.

## A2UI on A2A Agents

When serving agents with `LitestarA2A` (from the a2a optional extra), enable the A2UI extension through `A2AConfig`:

```python
from litestar_mcp.a2a import A2AA2UIConfig, A2AConfig

a2a_config = A2AConfig(
    a2ui=A2AA2UIConfig(
        accepts_inline_catalogs=False,
        required=False,
    )
)
```

The A2A plugin appends the A2UI extension to the Agent Card, negotiates extension headers per request, and stores incoming renderer capabilities and data models on request state. Use `encode_a2ui_data_part` and `decode_a2ui_data_part` to exchange A2UI message payloads inside A2A parts.

## AI Studio Export

Generate a Node.js, React, Vite, and TypeScript workbench from any Litestar MCP app using `litestar mcp export-aistudio` or `export_aistudio_project`:

```bash
litestar --app my_app.main:app mcp export-aistudio --output ./aistudio-app --overwrite
litestar --app my_app.main:app mcp export-aistudio \
  --output ./dist/my-mcp-studio.zip \
  --app-name "Service Health Studio" \
  --overwrite
```

The exported project includes a compiled snapshot of your tools, resources, prompts, skills, and UI surfaces, plus schema-generated mock fixtures. Pass `--format` with auto, dir, or zip to override archive detection from the output filename.

The generated dev server switches modes based on the `MCP_SERVER_URL` environment variable:

- **Mock mode (server URL unset)**: Serves schema-derived mock results locally so you can preview layouts and iterate in AI Studio Build before deploying a backend.
- **Live proxy mode (server URL set)**: Forwards tool, resource, prompt, and skill calls over Streamable HTTP to your running Litestar server, attaching `MCP_BEARER_TOKEN` as a bearer header when set.

The exported `.env.example` leaves the server URL, bearer token, and API key placeholders empty so secrets are supplied at runtime and never written into archives.

## Next Steps

- [Generative UI and AI Studio Reference](../reference/ui-and-aistudio.md): Full API signatures for surfaces, A2UI configuration, and project export.
- [CLI Reference](../reference/cli.md#litestar-mcp-export-aistudio): All export command flags and defaults.
- [Resources and URI Templates](resources.md): Author custom HTML UI resources directly.

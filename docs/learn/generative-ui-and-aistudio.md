---
title: Generative UI (A2UI v1.0) & AI Studio Build Export
---

# Generative UI (A2UI v1.0) & AI Studio Build Export

`litestar-mcp` provides native support for the declarative **A2UI v1.0** generative UI specification across both **MCP** (`org.a2ui/ui`) and **A2A 1.0** (`https://a2ui.org/a2a-extension/a2ui/v1.0`), first-class dual-surface compilation targeting **SEP-1865 MCP Apps** (`text/html;profile=mcp-app`) alongside A2UI v1.0, and a **Google AI Studio Build** project exporter (`litestar mcp export-aistudio`).

## A2UI v1.0 MCP Extension

The A2UI v1.0 MCP extension lets tools advertise declarative UI surfaces using the `org.a2ui/ui` (`A2UI_EXTENSION`) extension identifier, the `a2ui://` URI scheme (`A2UI_URI_SCHEME`), and the `application/a2ui+json` MIME type (`A2UI_MIME_TYPE`).

- **Automatic Capability Advertisement**: By default (`MCPConfig(a2ui=None)`), `LitestarMCP` inspects registered `a2ui://` resources, tools carrying `_meta["org.a2ui/ui"]`, and configured `A2UIConfig` reserved handlers. When any A2UI primitive is present—or when `MCPConfig(a2ui=True)` or `MCPConfig(a2ui=A2UIConfig(...))` is set—`server/discover` and `initialize` advertise `capabilities.extensions["org.a2ui/ui"]` with `agentCapabilities.supportedCatalogIds`, `agentCapabilities.acceptsInlineCatalogs`, and `agentCapabilities.supportedVersions`. Pass `MCPConfig(a2ui=False)` to suppress advertisement explicitly.
- **Wire Envelopes (`A2UIMessage`)**: A2UI payloads serialize as JSON arrays of single-operation `A2UIMessage` envelopes (`version: "1.0"`) carrying exactly one operation (`createSurface`, `updateComponents`, `updateDataModel`, `deleteSurface`, `callRendererFunction`, or `agentFunctionResponse`). Use `encode_a2ui_messages` and `decode_a2ui_messages` (or `UISurface.to_a2ui_messages()` / `UISurface.to_tool_result()`) to build validated payloads.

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

### Dual-Era Capability Negotiation and Data Model Sync

`MCPHandlerService` resolves incoming A2UI client capabilities (`MCPRequestContext.a2ui_capabilities`) across both `2026-07-28` stateless calls and `2025-*` session-based calls using `extract_a2ui_renderer_capabilities` in strict precedence order:

1. **MCP `2026-07-28` Per-Request Capabilities**: `params._meta["io.modelcontextprotocol/clientCapabilities"].extensions["org.a2ui/ui"]` (or explicit `client_capabilities["extensions"]["org.a2ui/ui"]`).
2. **Per-Call `params._meta.a2ui`**: `params._meta["a2ui"]["rendererCapabilities"]` or direct capability keys inside `params._meta["a2ui"]` (ignoring `rendererDataModel`-only objects).
3. **MCP `2025-*` Session Capabilities**: `capabilities.extensions["org.a2ui/ui"]` captured during `initialize` on `MCPSession`.

Synchronized renderer state is extracted via `extract_a2ui_renderer_data_model` onto `MCPRequestContext.a2ui_data_model`, checking `params._meta["org.a2ui/rendererDataModel"]` (`A2UI_RENDERER_DATA_MODEL_META_KEY`) first and falling back to `params._meta["a2ui"]["rendererDataModel"]`.

### Reserved App-Only Tools and Error Semantics

`A2UIConfig` supports four reserved app-only interactive callbacks defined by the A2UI v1.0 MCP extension (`A2UI_RESERVED_TOOLS`):

| Reserved Tool | `A2UIConfig` Callback | Required Arguments | Purpose |
| :--- | :--- | :--- | :--- |
| `a2ui_action` | `action_handler` | `name`, `surfaceId` | Dispatches user interaction events from an A2UI surface (`sourceComponentId`, `timestamp`, `context`). |
| `a2ui_error` | `error_handler` | `code`, `message` | Reports client-side surface rendering or validation errors (`surfaceId`, `path`, `details`). |
| `a2ui_call_function` | `call_function_handler` | `surfaceId`, `functionCallId`, `name` | Invokes a host-backed renderer function (`arguments`). |
| `a2ui_function_response` | `function_response_handler` | `functionCallId` | Delivers a `value` or `error` back for a renderer function call (`surfaceId`). |

Each configured handler is registered with `a2ui_reserved_tool_meta()` (`visibility: ["app"]` under both `"org.a2ui/ui"` and `"ui"`), JSON Schema 2020-12 input contracts (`a2ui_reserved_tool_schemas()`), and strict runtime enforcement:

- **Visibility Filtering**: When `MCPConfig.filter_app_only_tools=True`, `tools/list` omits reserved `a2ui_*` tools whenever an initialized caller advertises neither `a2ui_capabilities` nor `ui_capabilities`.
- **Capability Guard on `tools/call`**: Calling a reserved `a2ui_*` tool without `a2ui_capabilities` or `ui_capabilities` fails with JSON-RPC `-32021` (`MISSING_REQUIRED_CLIENT_CAPABILITY`) on MCP `2026-07-28`, or `-32602` (`INVALID_PARAMS`) on MCP `2025-*` sessions.

## Coexistence with SEP-1865 MCP Apps

You can target both A2UI-native hosts and SEP-1865 MCP Apps HTML iframe hosts (`io.modelcontextprotocol/ui`) from a single declarative component tree without duplicating route handlers or schemas.

- **Dual Tool Metadata (`a2ui_tool_meta`)**: Emits `_meta["org.a2ui/ui"]` (with `resourceUri: "a2ui://..."`, `mimeType: "application/a2ui+json"`, optional `visibility`, and `structuredContentSurfaceId`) alongside SEP-1865 `_meta["ui"]` (with `resourceUri: "ui://..."` and optional `visibility`).
- **Declarative Surface Builder (`UISurface`)**: Compose surfaces from typed frozen `msgspec.Struct` primitives (`Card`, `Column`, `Row`, `Text`, `Button`, `Input`, `Form`, `Table`, `TableColumn`, `Chart`, `ChartSeries`), RFC 6901 JSON Pointer bindings (`DataBinding("/summary")`), and `CallMcpToolAction` / `EventAction` triggers.
- **One-Call Dual Registration (`register_dual_ui_surface`)**: Registers both the `a2ui://<surface_id>` (`application/a2ui+json`) resource and the compiled SEP-1865 `ui://<surface_id>` (`text/html;profile=mcp-app`) resource on a `LitestarMCP` plugin or standalone `MCP` app, returning the combined `_meta` dictionary for `@mcp_tool(..., meta=...)`:

```python title="docs/examples/snippets/a2ui_dual_surface.py"
--8<-- "docs/examples/snippets/a2ui_dual_surface.py:example"
```

When a tool declares `structuredContentSurfaceId` in `_meta["org.a2ui/ui"]` (or passes `structured_content_surface_id` to `a2ui_tool_result` / `UISurface.to_tool_result`), `MCPHandlerService` preserves that binding on the returned tool result `_meta` so A2UI hosts can hydrate the surface data model directly from `structuredContent`.

## A2UI v1.0 A2A Extension

When serving agents with `LitestarA2A` (`litestar-mcp[a2a]`), configure `A2AConfig(a2ui=...)` to advertise and negotiate the official A2UI v1.0 A2A extension (`https://a2ui.org/a2a-extension/a2ui/v1.0`, `A2UI_A2A_EXTENSION`):

```python
from a2a.types import AgentCard
from litestar import Litestar
from litestar_mcp.a2a import A2AA2UIConfig, A2AConfig, LitestarA2A

a2a_config = A2AConfig(
    a2ui=A2AA2UIConfig(
        accepts_inline_catalogs=False,
        required=False,
    )
)
```

- **Agent Card Advertisement**: `LitestarA2A` clones the `AgentCard` via `attach_a2ui_extension(agent_card, config.a2ui_config)` (idempotently appending the `AgentExtension` entry with `supportedCatalogIds`, `acceptsInlineCatalogs`, and `required` under `capabilities.extensions`).
- **Header Negotiation**: Requests carrying `https://a2ui.org/a2a-extension/a2ui/v1.0` in either `A2A-Extensions` or legacy `X-A2A-Extensions` (`parse_a2a_extension_headers`) automatically activate the extension in `context.state["a2a_activated_extensions"]` when advertised and emit `A2A-Extensions` on the response.
- **Per-Turn Metadata Extraction**: On `SendMessageRequest`, `LitestarA2A` runs `extract_a2a_a2ui_capabilities` (`message.metadata["a2uiRendererCapabilities"]`) and `extract_a2a_a2ui_data_model` (`message.metadata["a2uiRendererDataModel"]`), storing deep copies in `context.state["a2ui_renderer_capabilities"]` and `context.state["a2ui_renderer_data_model"]`.
- **A2A `DataPart` Codecs**: Use `encode_a2ui_data_part(messages)` and `decode_a2ui_data_part(part)` (with `is_a2ui_data_part(part)`) to validate and exchange A2UI v1.0 message arrays inside `a2a.types.Part` (`media_type="application/a2ui+json"` and `metadata={"mimeType": "application/a2ui+json"}`).

## Google AI Studio Build Export

Export any `Litestar` + `LitestarMCP` application into a ready-to-run Google AI Studio Build React/Vite/Tailwind project via the `litestar mcp export-aistudio` CLI command or `export_aistudio_project(...)`:

```bash
# Export to a directory
litestar --app my_app.main:app mcp export-aistudio --output ./aistudio-app --overwrite

# Export directly as a deterministic .zip archive for AI Studio Build upload
litestar --app my_app.main:app mcp export-aistudio \
  --output ./dist/my-mcp-studio.zip \
  --app-name "Service Health Studio" \
  --description "Interactive A2UI workbench for service health." \
  --overwrite
```

Pass `--format auto|dir|zip` to override automatic `.zip` suffix inference, and see the [CLI Reference](../reference/cli.md#litestar-mcp-export-aistudio) for all flags.

### Exported Project Structure and Secrets

The generated project targets **Node.js 22** (`engines.node >= 22.0.0`), **React 19**, **Vite 6**, **Tailwind CSS v4**, **Express**, and **TypeScript**, listening on `http://0.0.0.0:3000`:

- `metadata.json`, `package.json`, `tsconfig.json`, `vite.config.ts`, `index.html`, and `README.md`
- `server.ts`: Express + Vite middleware server exposing `/api/*` endpoints and static asset serving
- `src/catalog/generatedCatalog.ts`: Compile-time snapshot of discovered tools, resources, prompts, skills, and `AIStudioSurfaceLink` entries
- `src/components/A2UISurfaceRenderer.tsx` and `src/components/ToolWorkbench.tsx`: Interactive A2UI v1.0 renderer (`createSurface`, `updateComponents`, `updateDataModel`, `deleteSurface`, `callMcpTool`) and tool/resource/prompt/skill workbench
- `src/mocks/mcpMocks.ts`: Repeatable JSON Schema 2020-12 mock fixtures (`MOCK_TOOL_DATA`, `MOCK_RESOURCE_DATA`)
- `.env.example`: Strictly empty secret placeholders (`MCP_SERVER_URL=`, `MCP_BEARER_TOKEN=`, `GEMINI_API_KEY=`) so runtime credentials are injected via Google AI Studio Build secrets or a local `.env` without ever baking tokens into exported files.

### Streamable HTTP Proxy and Zero-Backend Mock Mode

`server.ts` switches cleanly between live MCP execution and zero-backend prototyping based on `MCP_SERVER_URL`:

- **Live Streamable HTTP Proxy**: When `MCP_SERVER_URL` is configured, `/api/mcp/tools/call`, `/api/mcp/resources/read`, `/api/mcp/prompts/get`, and `/api/mcp/skills/list` forward JSON-RPC 2.0 requests (`POST`, `Accept: application/json, text/event-stream`) with `MCP-Protocol-Version: 2026-07-28`, `Mcp-Method`, `Mcp-Name`, `params._meta["io.modelcontextprotocol/clientCapabilities"]` (advertising both `org.a2ui/ui` and `io.modelcontextprotocol/ui`), `params._meta["org.a2ui/rendererDataModel"]`, and `Authorization: Bearer <MCP_BEARER_TOKEN>` when set. `GET /api/health` reports `mode: "live"`.
- **Zero-Backend Mock Mode**: When `MCP_SERVER_URL` is unset, `server.ts` serves schema-derived mock results from `src/mocks/mcpMocks.ts` across `/api/mcp/*` and `GET /api/health` reports `mode: "mock"`, allowing immediate preview and UI iteration inside AI Studio Build before connecting a live Litestar backend.

For full class and function signatures, see the [Generative UI (A2UI) & AI Studio Export API](../reference/ui-and-aistudio.md) and [Resources & URI Templates](resources.md).

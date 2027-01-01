---
title: Tools & Annotations
---

# Tools and Annotations

Tools let a model call your application logic with validated JSON inputs. Add `mcp_tool=True` to any Litestar route to publish it as an MCP tool while keeping normal HTTP behavior.

```python title="marking_tools.py"
--8<-- "docs/examples/snippets/marking_tools.py:example"
```

When a client calls a tool, Litestar builds an in-memory request and runs your guards, middleware, validation, and dependency providers before executing the handler.

## Inputs and Function Tools

Input schemas are built automatically from your handler's path, query, header, and body annotations. Structured body models such as `msgspec.Struct`, dataclasses, and `TypedDict` expand into JSON Schema properties, while internal dependencies stay hidden.

You can also register plain typed functions outside HTTP routes with `@tool` and `LitestarMCP.register_tool`:

```python
import msgspec
from litestar import Litestar

from litestar_mcp import LitestarMCP, tool


class LineItem(msgspec.Struct):
    quantity: int


@tool
async def total_quantity(items: list[LineItem], label: str | None = "order") -> dict[str, object]:
    """Sum item quantities across a structured order list."""
    return {"quantity": sum(item.quantity for item in items), "label": label}


plugin = LitestarMCP()
plugin.register_tool(total_quantity)
app = Litestar(plugins=[plugin])
```

Inside any tool call, inject `mcp_context: NamedDependency[MCPRequestContext]` (or `ctx: MCPRequestContext` on `@tool` functions) to read client-supplied metadata from `mcp_context.meta`, and treat those values as untrusted input.

When you need custom JSON Schema constraints such as disallowing extra keys or union rules, pass an explicit `input_schema`:

```python title="tool_explicit_input_schema.py"
--8<-- "docs/examples/snippets/tool_explicit_input_schema.py:example"
```

## Annotations

Tool annotations tell clients whether an operation reads data, deletes data, or is safe to repeat. By default, Litestar infers baseline hints from each route's HTTP method:

| HTTP Method | Read Only | Destructive | Idempotent |
| :--- | :--- | :--- | :--- |
| GET, HEAD, QUERY | True | False | True |
| PUT | False | Omitted | True |
| DELETE | False | True | True |
| POST, PATCH | False | Omitted | Omitted |

Override inferred hints per route with `mcp_read_only`, `mcp_annotations`, or `@mcp_tool(annotations=...)`. Set `MCPConfig(infer_http_method_annotations=False)` to emit annotations only when declared explicitly.

```python title="tool_annotations.py"
--8<-- "docs/examples/snippets/tool_annotations.py:example"
```

## Structured Output

Tools can advertise a JSON output schema and return typed structured data alongside text content. Enable schema generation globally with `MCPConfig(auto_output_schema=True)` or control it per route with `output_schema`:

| Per-Route Setting | Global Auto Setting | Behavior |
| :--- | :--- | :--- |
| Explicit dict | False or True | Publishes the supplied dictionary as the tool's output schema. |
| True | False or True | Generates an object output schema from the handler's return annotation. |
| False | False or True | Skips output schema advertisement even when auto output schemas are enabled. |
| None (default) | True | Generates an output schema when the return type maps to a JSON object. |
| None (default) | False | Omits the output schema unless set on the route. |

Any successful tool returning a dict or structured model automatically populates `structuredContent` alongside the JSON text block. Route and app `type_encoders` apply consistently to both text and structured output.

Returning `MCPToolResult` passes your custom content blocks through directly without double-wrapping. If a tool advertises an object output schema and returns a list or scalar at runtime, the call reports a tool error with `isError: true`.

## UI Links and Tasks

Pair a structured tool with an interactive HTML or A2UI view by attaching UI metadata pointing at a `ui://` resource. See [Generative UI and AI Studio](generative-ui-and-aistudio.md) for dual-surface helpers and client UI capability checks.

```python title="mcp_apps_and_structured.py"
--8<-- "docs/examples/snippets/mcp_apps_and_structured.py:example"
```

Set visibility to `["app"]` in UI metadata for helper tools meant only for embedded views. Enable `MCPConfig(filter_app_only_tools=True)` to hide app-only tools from standard tool listings while keeping them callable from UI views.

For long-running tools, enable background execution with `task_support="optional"` or `"required"`, and add `task_input_before_start=True` when confirmation must happen before queueing. See [MCP Tasks](../queues/mcp-tasks.md) and [Confirming Sensitive Tool Calls](../security/authorization-and-scopes.md#confirming-sensitive-tool-calls).

## Binary Content

Return `MCPToolResult`, `MCPResourceLink`, or `MCPBlobResource` when a tool needs binary payloads, resource links, or multiple content blocks:

```python title="tool_binary_content.py"
--8<-- "docs/examples/snippets/tool_binary_content.py:example"
```

Embedded binary blobs are base64-encoded and capped by `MCPConfig.max_blob_bytes` (default 25 MiB). Prefer `MCPResourceLink` for large files so clients fetch payloads on demand.

## Error Handling

Handler exceptions and invalid tool arguments return inside the tool payload with `isError: true` so the model can recover. Routing and protocol failures return a JSON-RPC error object instead:

| Failure Condition | Response Shape | HTTP Status |
| :--- | :--- | :--- |
| Invalid or missing tool arguments | Tool result with `isError: true` and JSON Pointer error paths | 200 OK |
| Non-object arguments payload | Tool result with `isError: true` | 200 OK |
| Handler exception or guard rejection | Tool result with `isError: true` | 200 OK |
| Non-object return when output schema is set | Tool result with `isError: true` | 200 OK |
| Unknown or filtered tool name | JSON-RPC invalid-params error | 400 Bad Request |
| Missing required client capability | JSON-RPC missing-capability error listing required features | 400 Bad Request |

## Next Steps

- [Resources and URI Templates](resources.md): Serve static files, URI templates, and UI views.
- [Completions and Elicitation](completions-and-elicitation.md): Collect structured user input during tool calls.
- [Primitives and Registry Reference](../reference/primitives-and-skills.md): Full decorator and registry signatures.

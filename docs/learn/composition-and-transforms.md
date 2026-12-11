---
title: Composition & Transforms
---

# Composition and Transforms

Compose modular MCP servers in process, reshape tool contracts, filter catalogs per caller, and collapse large tool lists without modifying your route handlers.

```python
from litestar_mcp import MCP, Visibility

billing = MCP("billing")


@billing.tool(tags=["public"])
async def get_invoice(invoice_id: str) -> dict[str, str]:
    """Fetch a billing invoice by identifier."""
    return {"invoice_id": invoice_id, "status": "paid"}


@billing.resource("billing://ledger/summary")
async def ledger_summary() -> dict[str, int]:
    """Return the current ledger summary."""
    return {"open_invoices": 2}


gateway = MCP("gateway")
gateway.mount(
    billing,
    namespace="billing",
    transforms=[Visibility.allow(tags=["public"])],
)
```

In this example, clients see `billing_get_invoice` and `billing://billing/ledger/summary`. Every mounted call stays in memory and carries the caller's request context into the child server.

--8<-- "tools/docs/includes/diagram-composition-and-codemode.html"

## Providers and Transforms

Each server gathers primitives from its local routes plus any added `Provider` instances, then passes them through an ordered list of reversible `Transform` layers.

Transforms run inner-to-outer when listing catalogs and outer-to-inner when handling calls. Register server-wide layers through `MCPConfig` or the server's provider and transform methods, and wrap a single provider in `ScopedProvider` for local rules.

During app shutdown, Litestar awaits cleanup hooks on every provider that defines a close method, including mounted child servers and outbound HTTP clients.

## Mounting Servers

Call `mount` on your server or plugin to attach a child server via `MountedServerProvider`. Passing a namespace string adds a `Namespace` transform around the mounted server after any child transforms.

`Namespace` prefixes tool and prompt names with an underscore by default and supports two reversible URI modes for resources:

- **Path mode (`resource_mode="path"`, default)**: Rewrites `billing://invoices/42` to `billing://eu/invoices/42`.
- **Scheme mode (`resource_mode="scheme"`)**: Rewrites `billing://invoices/42` to `eu+billing://invoices/42`.

On invocation, the namespace layer removes its prefix before forwarding the call and rejects any unmatched name or URI with an invalid-params error.

## Tool Transforms

`ToolTransform` reshapes one tool's public interface without editing the underlying handler. You can rename the tool, rewrite descriptions, rename arguments, merge metadata, and inject server-controlled `hidden_args`:

```python
from litestar_mcp import MCP, ToolTransform

server = MCP("search")


@server.tool("raw_query")
async def raw_query(q: str, tenant_id: str, limit: int = 10) -> dict[str, object]:
    """Run a tenant-scoped document query."""
    return {"tenant_id": tenant_id, "query": q, "limit": limit}


server.add_transform(
    ToolTransform(
        "raw_query",
        name="search_docs",
        description="Search workspace documentation.",
        arg_renames={"q": "query"},
        arg_descriptions={"query": "Search keywords."},
        hidden_args={"tenant_id": "workspace-default"},
    )
)
```

Calls block by default when a client uses the old tool name, a pre-rename parameter name, or a hidden argument name. Valid inputs map back to the inner names and merge with copied hidden values.

## Visibility and Versioning

`Visibility` filters tools, resources, templates, and prompts using static allow and deny helpers or a custom sync or async predicate taking the primitive kind, descriptor, and request context:

```python
from litestar_mcp import MCP, Visibility
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.transforms import PrimitiveKind


def only_admin_for_ops(kind: PrimitiveKind, descriptor: object, context: MCPRequestContext | None) -> bool:
    """Expose ops-tagged primitives only to authenticated admin callers."""
    del kind
    tags = getattr(descriptor, "tags", ())
    if "ops" not in tags:
        return True
    request = context.request if context is not None else None
    user = getattr(request, "user", None)
    roles = user.get("roles", ()) if isinstance(user, dict) else ()
    return "admin" in roles


server = MCP("workspace")
server.add_transform(Visibility(only_admin_for_ops))
```

Visibility rules run on both listing and direct invocation. If a predicate returns false or raises an error, access is blocked by default so hidden primitives cannot be guessed.

To serve multiple versions of one primitive, pass a `version` string when registering tools, resources, or prompts, then layer `VersionFilter`:

```python
from litestar_mcp import MCP, VersionFilter

server = MCP("analytics")


@server.tool("summarize", version="1.0.0")
async def summarize_v1(text: str) -> dict[str, str]:
    """Summarize text using version 1 format."""
    return {"version": "1.0.0", "summary": text[:80]}


@server.tool("summarize", version="2.0.0")
async def summarize_v2(text: str) -> dict[str, str]:
    """Summarize text using version 2 format."""
    return {"version": "2.0.0", "summary": text[:160]}


server.add_transform(VersionFilter(min_version="1.0.0", max_version="2.0.0", deduplicate="all"))
```

By default, version filtering keeps only the highest matching version per name. Callers can target a specific advertised version by sending the `litestar_mcp/version` key in request metadata.

## CodeMode

When a server exposes dozens or hundreds of tools, `CodeMode` replaces the full catalog with three compact meta-tools: search, schema inspection, and sandboxed code execution.

```python
from litestar_mcp import CodeMode, CodeModeConfig, MCP, Visibility

server = MCP("platform")
server.add_transform(Visibility.allow(tags=["safe"]))
server.add_transform(
    CodeMode(
        CodeModeConfig(
            enable_execute=True,
            hide_underlying_tools=True,
            passthrough_tools=("health_check",),
            max_tool_calls=8,
            timeout_seconds=5.0,
        )
    )
)
```

Place `CodeMode` outside `Visibility` so each caller searches, inspects, and runs only the tools permitted for that request. When underlying tools are hidden, direct calls to non-passthrough tools are blocked by default.

The execution runner walks a restricted Python AST without using eval or exec, blocks imports and private attributes, and enforces call, step, size, and timeout limits from `CodeModeConfig`. Limit violations return a structured tool error rather than crashing the server.

## Next Steps

- [Proxies and OpenAPI Import](proxies-and-openapi.md): Attach remote MCP servers and local OpenAPI specs as providers.
- [Composition, Transforms, Proxy and OpenAPI Reference](../reference/composition-and-openapi.md): Full descriptor, provider, transform, and code-mode APIs.

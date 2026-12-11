---
title: Server Composition, Transforms & OpenAPI Import
---

# Server Composition, Transforms & OpenAPI Import

`litestar-mcp` layers a composable `Provider` and `Transform` pipeline over local Litestar routes, mounted in-process MCP servers, fail-closed remote MCP proxies, and imported OpenAPI 3.x REST specifications. Every provider speaks one immutable descriptor contract, and every transform applies reversibly across list and invocation phases without mutating shared route handlers.

## Provider and Transform Architecture

A server's MCP surface is assembled from its local `Registry` entries plus any additional `Provider` instances, shaped by an ordered chain of reversible `Transform` layers:

| Building Block | Role | Key Classes |
| :--- | :--- | :--- |
| **Descriptors** | Frozen `msgspec.Struct` records carrying `name` or `uri`, schemas, `version`, `tags`, `meta`, `source_provider`, and original identifiers. | `ToolDescriptor`, `ResourceDescriptor`, `ResourceTemplateDescriptor`, `PromptDescriptor` |
| **Providers** | Async sources implementing `list_tools`, `call_tool`, `list_resources`, `list_resource_templates`, `read_resource`, `list_prompts`, and `get_prompt`. | `Provider`, `LocalProvider`, `MountedServerProvider`, `ProxyProvider`, `OpenAPIProvider`, `ScopedProvider` |
| **Transforms** | Reversible pipeline hooks intercepting listing and invocation (`tools/call`, `resources/read`, `prompts/get`). | `Transform`, `BaseTransform`, `Namespace`, `ToolTransform`, `Visibility`, `VersionFilter`, `CodeMode` |
| **Request Catalog** | Request-scoped lazy descriptor view and version channel built fresh per RPC with zero cross-request cache bleed. | `PipelineCatalog` |

Transforms run **inner-to-outer** during listing (`tools/list`, `resources/list`, `resources/templates/list`, `prompts/list`) and **outer-to-inner** during invocation (`tools/call`, `resources/read`, `prompts/get`). Wrap a single provider in `ScopedProvider(provider, transforms=[...])` for provider-local transforms, or register server-wide providers and transforms via `MCPConfig(providers=[...], transforms=[...])`, `LitestarMCP.add_provider(...)` / `add_transform(...)`, or `MCP.add_provider(...)` / `add_transform(...)`.

During application shutdown (`LitestarMCP.on_shutdown`), `litestar-mcp` automatically awaits `close()` on every registered provider that defines a cleanup hook (including mounted child providers, proxy HTTP pools, and OpenAPI HTTP clients).

## Mounting Sub-Servers and Namespacing

Use `MCP.mount(...)` or `LitestarMCP.mount(...)` to compose modular `MCP` or `LitestarMCP` servers in-process without opening network sockets. Passing `namespace=` wraps the child `MountedServerProvider` in a `ScopedProvider` with `Namespace(namespace)` as its outermost transform; any explicit `transforms=` run inner-to-outer before the namespace prefix is applied:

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

In the example above, callers see `billing_get_invoice` on `tools/list` and `billing://billing/ledger/summary` on `resources/list` (default `resource_mode="path"`). Self-mounting a server onto itself raises `ValueError`, and every mounted call propagates the caller's `MCPRequestContext` (including frozen `context.meta` and version selection) into the child server's live `MCPHandlerService`.

`Namespace(prefix, *, separator="_", resource_mode="path")` validates `prefix` against `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` and supports two reversible resource URI modes:

- **`resource_mode="path"`** (default): Prefixes `{scheme}://{rest}` as `{scheme}://{prefix}/{rest}` (for example `billing://invoices/42` becomes `billing://eu/invoices/42`).
- **`resource_mode="scheme"`**: Prefixes `{scheme}://{rest}` as `{prefix}+{scheme}://{rest}` (for example `eu+billing://invoices/42`).

On invocation, `Namespace` strips its prefix before delegating to `call_next` and fails closed with JSON-RPC `INVALID_PARAMS` (`-32602`) whenever a tool name, prompt name, or resource URI does not match the namespace.

## Reshaping Tools and Enforcing Visibility

### Tool Renaming and Hidden Arguments

`ToolTransform` reshapes a single tool's public contract without editing the underlying route handler. It supports renaming the tool (`name=`), overriding `description=` and `title=`, renaming input parameters (`arg_renames=`), rewriting parameter descriptions (`arg_descriptions=`), injecting server-controlled `hidden_args=`, and deep-merging `extra_meta=`:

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

`ToolTransform` enforces its reshaped schema fail-closed on `tools/call`:

- Calling the original pre-rename tool name (`raw_query`) is rejected with `INVALID_PARAMS`.
- Supplying a hidden argument (`tenant_id`) or a stale pre-rename parameter name (`q`) is rejected with `INVALID_PARAMS`.
- Valid external arguments are mapped back to inner parameter names and combined with deep-copied `hidden_args` before calling `call_next`.

### Fail-Closed Runtime Visibility

`Visibility` filters tools, resources, resource templates, and prompts dynamically using a sync or async predicate `(kind, descriptor, context) -> bool`, where `kind` is `"tool"`, `"resource"`, `"resource_template"`, or `"prompt"`. Static allowlist and denylist helpers are available via `Visibility.allow(names=..., tags=...)` and `Visibility.deny(names=..., tags=...)`:

```python
from litestar_mcp import MCP, Visibility
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.transforms import PrimitiveKind


def only_admin_for_ops(kind: PrimitiveKind, descriptor: object, context: MCPRequestContext | None) -> bool:
    """Expose ops-tagged primitives exclusively to authenticated admin callers."""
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

`Visibility` is evaluated identically on both listing and direct invocation (`tools/call`, `resources/read`, `prompts/get`) against a request-scoped `PipelineCatalog`. If the predicate returns `False` or raises any exception, `Visibility` logs a warning, denies access fail-closed, and returns JSON-RPC `INVALID_PARAMS` (`-32602`) so callers cannot bypass filtering by guessing hidden primitive names under stateless MCP `2026-07-28`.

## Component Versioning and Version Filtering

Register multiple versions of the same tool, resource, resource template, or prompt by passing `version=` to `@mcp_tool`, `@mcp_resource`, `@mcp_prompt`, `@mcp.tool`, `@mcp.resource`, or `@mcp.prompt`, or by setting `mcp_version`, `mcp_tool_version`, `mcp_resource_version`, or `mcp_prompt_version` on route `opt`:

```python
from litestar_mcp import MCP, VersionFilter

server = MCP("analytics")


@server.tool("summarize", version="1.0.0")
async def summarize_v1(text: str) -> dict[str, str]:
    """Summarize text using the v1 format."""
    return {"version": "1.0.0", "summary": text[:80]}


@server.tool("summarize", version="2.0.0")
async def summarize_v2(text: str) -> dict[str, str]:
    """Summarize text using the v2 format."""
    return {"version": "2.0.0", "summary": text[:160]}


server.add_transform(
    VersionFilter(
        min_version="1.0.0",
        max_version="2.0.0",
        deduplicate="all",
    )
)
```

- **Wire Advertisement and Selection**: Descriptors expose their version under `_meta["litestar_mcp/version"]` (`VERSION_META_KEY`). Callers target a specific version on `tools/call`, `resources/read`, or `prompts/get` by passing `params._meta["litestar_mcp/version"]`, which `MCPController` freezes onto `MCPRequestContext.meta`.
- **SemVer Bounds and Deduplication**: `VersionFilter` orders versions via `parse_version_key` (`major[.minor[.patch]][-prerelease]`, ranking stable releases above prereleases). By default (`deduplicate="highest"`), each primitive collapses to its highest matching version; set `deduplicate="all"` to advertise every matching version simultaneously, and set `include_unversioned=False` to exclude unversioned entries.
- **Invocation Enforcement**: During invocation, `VersionFilter` resolves the permitted version through `PipelineCatalog.select_version(...)` and rejects out-of-range or excluded version requests with `INVALID_PARAMS`.

## Sandboxed Code Mode

For servers exposing dozens or hundreds of tools, `CodeMode` replaces (or augments when `hide_underlying_tools=False`) the visible tool catalog with three compact meta-tools:

- `search_tools(query="", tags=None, limit=10)`: Case-insensitive keyword and tag search over the caller's live visible tool descriptors.
- `get_tool_schema(names=[...])`: On-demand inspection of `inputSchema`, `outputSchema`, `annotations`, and `version` for named tools.
- `execute_code(code="...")` (when `enable_execute=True`): Multi-step orchestration of visible inner tools using `await call_tool(name, arguments)` inside an AST-sandboxed evaluator.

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

Because `CodeMode` sits outside `Visibility` in the pipeline and evaluates inner descriptors fresh per request through `PipelineCatalog` (with zero cross-request caching), each tenant can search, inspect, and invoke only the tools permitted for that request. When `hide_underlying_tools=True`, direct `tools/call` requests targeting non-passthrough tools fail closed with `INVALID_PARAMS`.

The `execute_code` evaluator walks a strict Python AST allowlist with **zero `eval()` or `exec()`**:

- **Blocked Constructs**: `import`, `def`, `class`, `lambda`, `try`, `with`, f-strings, async comprehensions, bit shifts, `**` unpacking, attribute/subscript mutation, and any identifier or attribute starting with `_`.
- **Closed Method Allowlist**: Only exact methods on `dict` (`get`, `keys`, `values`, `items`, `copy`), `list` (`count`, `index`, `copy`), and `str` (excluding `format` and `format_map`) are callable alongside allowlisted pure builtins and `call_tool`.
- **Hard Resource Limits**: `CodeModeConfig` bounds `max_code_bytes` (`8_192`), `max_ast_nodes` (`200`), `max_ast_depth` (`32`), `max_tool_calls` (`16`), `max_loop_iterations` (`1_000`), `max_steps` (`10_000`, yielding via `anyio.lowlevel.checkpoint()` every 64 steps), `max_collection_size` (`10_000`), `max_string_length` (`65_536`), `max_int_bits` (`256`), and `timeout_seconds` (`10.0` via `anyio.fail_after`). Violations return a structured `isError: true` tool result rather than crashing the worker loop.

## Remote MCP Proxying

Use `create_proxy(...)` (or `MCP.as_proxy(...)` for a standalone proxy server) to expose a remote Streamable HTTP MCP server—or any `RemoteMCPClient` such as `StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`, or `ClientGroup`—as a `Provider` forwarding tools, resources, URI templates, and prompts:

```python
from litestar_mcp import (
    HeaderForwardingPolicy,
    MCP,
    OutboundURLPolicy,
    create_proxy,
)

gateway = MCP("edge-gateway")
gateway.add_provider(
    create_proxy(
        "https://inventory.example.com/mcp",
        namespace="inventory",
        url_policy=OutboundURLPolicy(
            allowed_hosts=("inventory.example.com",),
            require_host_allowlist=True,
            allow_insecure_http=False,
            allow_private_networks=False,
        ),
        header_policy=HeaderForwardingPolicy(
            allowed_headers=("x-tenant-id", "x-request-id"),
            forward_authorization=False,
            static_headers={"X-Gateway": "litestar-mcp"},
        ),
    )
)
```

Both network and header policies fail closed by default:

- **`OutboundURLPolicy`**: Requires HTTPS (`allow_insecure_http=False`), requires a non-empty `allowed_hosts` allowlist (`require_host_allowlist=True`), blocks userinfo credentials and URI fragments, blocks loopback, private, link-local, CGNAT, NAT64, and IPv4-mapped IPv6 addresses (`allow_private_networks=False`), validates every live DNS resolution via `resolve_and_validate_url`, and disables HTTP `3xx` redirects (`follow_redirects=False`, raising `URLPolicyError`).
- **`HeaderForwardingPolicy`**: Forwards zero caller headers by default (`allowed_headers=()`, `forward_authorization=False`). It unconditionally strips hop-by-hop headers (`Host`, `Connection`, `Cookie`, `Transfer-Encoding`, etc.) and MCP framing headers (`Mcp-Session-Id`, `Mcp-Method`, `Mcp-Name`, `MCP-Protocol-Version`), rejects CR/LF or NUL header injection, isolates headers per concurrent request, and formats credentials from an optional sync or async `create_proxy(..., token_provider=...)` callback using `auth_header_name` and `token_prefix`.

## OpenAPI Import

Turn any OpenAPI 3.0 or 3.1 specification into MCP tools with `MCP.from_openapi(...)` for a standalone server, or `import_openapi(...)` to attach an `OpenAPIProvider` to an existing `MCP` or `LitestarMCP` instance:

```python
from pathlib import Path

from litestar_mcp import MCP, OpenAPIImportConfig, OutboundURLPolicy
from litestar_mcp.mcp import import_openapi

petstore_server = MCP.from_openapi(
    Path("specs/petstore.yaml"),
    name="petstore",
    base_url="https://api.example.com/v1",
    allowed_hosts=("api.example.com",),
    include_tags=("pets",),
    headers={"Accept": "application/json"},
)

provider = import_openapi(
    Path("specs/billing.json"),
    config=OpenAPIImportConfig(
        base_url="https://billing.example.com",
        url_policy=OutboundURLPolicy(allowed_hosts=("billing.example.com",)),
        exclude_operations=("deleteAccount",),
        max_ref_depth=16,
        max_ref_resolutions=256,
        max_response_bytes=2 * 1024 * 1024,
    ),
)
petstore_server.add_provider(provider)
```

Key guarantees of the OpenAPI importer:

- **Local-Only Spec Loading**: Accepts an OpenAPI 3.x `Mapping`, raw JSON/YAML `str` or `bytes`, or a local `Path` within `max_spec_bytes` (default `5 MiB`). Remote spec URLs and Swagger 2.0 documents are rejected with `ValueError`.
- **Bounded Local Reference Resolution**: Expands only local RFC 6901 `#/` JSON Pointer `$ref` entries up to `max_ref_depth` (`16`) and `max_ref_resolutions` (`256`). External `http://` or `file://` `$ref` targets raise `ValueError`, and recursive cycles safely degrade to `{"type": "object"}`.
- **Fail-Closed HTTP Execution**: Enforces `OutboundURLPolicy` and live DNS resolution against the target API, disables redirects (`follow_redirects=False`), percent-encodes path parameters to block path traversal, and caps streamed response bodies at `max_response_bytes` (default `5 MiB`).
- **Annotations and Result Mapping**: Infers MCP `ToolAnnotations` from HTTP methods (`GET`, `HEAD`, and `QUERY` as read-only and idempotent; `PUT` as idempotent; `DELETE` as destructive and idempotent; `POST` and `PATCH` as mutating). HTTP `2xx` JSON object responses populate `structuredContent`, while `3xx`, `4xx`, `5xx`, oversized responses, and transport errors return `isError: true`.

For complete class, struct, and method signatures, see the [Composition, Transforms, Proxy & OpenAPI API](../reference/composition-and-openapi.md) and [Multi-Transport MCP Clients & OAuth](multi-transport-client.md).

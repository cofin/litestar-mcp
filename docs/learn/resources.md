---
title: Resources & URI Templates
---

# Resources and URI Templates

Resources expose read-only data—such as config snapshots, OpenAPI schemas, files, or UI views—addressed by URI. Mark a Litestar route with `mcp_resource` or register a parameterized template to serve dynamic paths.

## Static and Template URIs

A URI without placeholders registers as a static resource and keeps its exact scheme (defaulting to `litestar://<name>`). A URI containing `{var}` segments registers as an RFC 6570 Level 1 template and never duplicates a static entry.

```python title="marking_resources.py"
--8<-- "docs/examples/snippets/marking_resources.py:example"
```

Pass `mcp_resource_template` (or `@mcp_resource(uri_template=...)`) to match concrete URIs and bind extracted path variables directly to handler arguments:

```python title="resource_template.py"
--8<-- "docs/examples/snippets/resource_template.py:example"
```

Each `{var}` placeholder matches one non-empty path segment and does not cross slashes. When two templates match the same URI, the first registered template wins.

Every app also exposes its live OpenAPI document automatically at `litestar://openapi` as JSON, even when MCP transport routes are hidden from HTTP docs.

## MIME Types and Blobs

Litestar chooses text or base64 blob encoding based on the resolved MIME type. Explicit `mcp_resource_mime_type` or `@mcp_resource(mime_type=...)` overrides Litestar's route media type, followed by sensible JSON, text, or binary defaults.

Text-compatible types such as JSON, XML, YAML, and `text/*` return UTF-8 text. Binary types return base64 blobs up to `MCPConfig.max_blob_bytes` (default 25 MiB).

```python title="resource_binary.py"
--8<-- "docs/examples/snippets/resource_binary.py:example"
```

Parameterized media types such as `text/html;profile=mcp-app` are preserved on resource reads, and standalone string or byte resources pass through raw without JSON quoting.

## UI Resources

Serve interactive UI panels as static or templated resources using the `ui://` scheme and `text/html;profile=mcp-app` MIME type:

```python
from litestar import Litestar, get

from litestar_mcp import LitestarMCP, mcp_resource


@get("/ui/orders")
@mcp_resource(
    "orders_panel",
    uri="ui://widgets/orders",
    mime_type="text/html;profile=mcp-app",
    title="Orders Panel",
    meta={"ui": {"csp": {"connectDomains": ["https://api.example.com"]}}},
)
async def orders_panel() -> str:
    """Serve the interactive MCP App HTML bundle."""
    return "<main id='orders-panel'>Orders ready</main>"


app = Litestar(route_handlers=[orders_panel], plugins=[LitestarMCP()])
```

Registering a `ui://` resource or UI tool automatically advertises the MCP Apps extension during discovery. See [Generative UI and AI Studio](generative-ui-and-aistudio.md) for dual A2UI and HTML surfaces.

## URI Precedence

Resource reads check sources in order: the built-in `litestar://openapi` document first, configured `skill://` Agent Skills second, concrete route resources third, and URI templates last.

!!! warning "Reserve skill:// for Agent Skills"
    When `MCPConfig.skills` is enabled, all `skill://` URIs resolve through the skill catalog. Do not assign `skill://` URIs to regular route handlers.

## Subscriptions

Broadcast resource updates from Python when underlying data changes or new resources are added at runtime:

- Call `plugin.registry.notify_resource_updated(uri)` to notify active subscribers for one URI.
- Call `plugin.registry.notify_resources_list_changed()` to notify connected clients that the resource list changed.
- Pass `MCPConfig(subscription_authorizer=...)` to authorize each caller before allowing a subscription on a URI.
- Pass a Litestar `ChannelsPlugin` to `MCPConfig(subscription_channels=...)` to fan out update events across worker replicas.

See [Discovery and Streamable HTTP](discovery.md) for client subscription streams, session-backed `GET` SSE channels, and wire protocols.

## Error Behavior

Unlike tools, resource reads return JSON-RPC errors rather than `isError: true` payloads. Unknown or filtered URIs return an invalid-params error with the requested URI in `error.data`.

Handler exceptions, guard rejections, payloads exceeding `max_blob_bytes`, and skill digest mismatches return a JSON-RPC internal error.

## Next Steps

- [Generative UI and AI Studio](generative-ui-and-aistudio.md): Build interactive dual-surface views and export AI Studio apps.
- [Agent Skills](skills.md): Publish `SKILL.md` directories under `skill://` URIs.
- [Primitives and Registry Reference](../reference/primitives-and-skills.md): Decorator and registry API details.

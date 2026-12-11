---
title: Proxies & OpenAPI Import
---

# Proxies and OpenAPI Import

Bring external MCP servers and existing REST APIs into your Litestar MCP gateway using `create_proxy` and `MCP.from_openapi`. Both providers plug into the [Composition and Transforms](composition-and-transforms.md) pipeline and block unlisted outbound hosts by default.

## Remote Proxies

Use `create_proxy` to attach a remote Streamable HTTP MCP server—or any client transport—as a `ProxyProvider` that forwards tools, resources, URI templates, and prompts:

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
        url_policy=OutboundURLPolicy(allowed_hosts=("inventory.example.com",)),
        header_policy=HeaderForwardingPolicy(
            allowed_headers=("x-tenant-id", "x-request-id"),
            forward_authorization=False,
            static_headers={"X-Gateway": "litestar-mcp"},
        ),
    )
)
```

Use `MCP.as_proxy` when you want a dedicated proxy server without local routes. You can also pass an existing Streamable HTTP, stdio, legacy SSE, or client-group transport directly into the proxy helper.

### Header Forwarding

`HeaderForwardingPolicy` forwards no caller headers by default so credentials and cookies never leak upstream by accident:

- List specific safe headers in `allowed_headers` to forward them per request.
- Hop-by-hop headers (such as Host, Connection, and Cookie) and MCP framing headers are always stripped.
- Pass a sync or async `token_provider` callback when the gateway injects its own upstream bearer token.

## OpenAPI Import

Turn a local OpenAPI 3.0 or 3.1 specification into MCP tools with `MCP.from_openapi` for a standalone server, or `import_openapi` to attach an `OpenAPIProvider` to an existing app:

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
        max_response_bytes=2 * 1024 * 1024,
    ),
)
petstore_server.add_provider(provider)
```

OpenAPI import applies four safeguards by default:

1. **Local specs only**: Accepts an OpenAPI 3.x dict, raw JSON or YAML text, or a local file path up to 5 MiB by default. Remote spec URLs and Swagger 2.0 files are rejected.
2. **Bounded local references**: Expands only local JSON Pointer references up to configured depth and count limits. External file or HTTP references are rejected, and recursive cycles fall back to generic objects.
3. **Safe path and response handling**: Path parameters are percent-encoded to prevent traversal, and streamed responses stop at `max_response_bytes` (default 5 MiB).
4. **Annotations and structured results**: HTTP verbs infer read-only, idempotent, and destructive tool hints automatically. Successful JSON object responses populate structured content, while HTTP errors or oversized bodies return tool errors.

## Host Allowlists

Both proxy providers and OpenAPI providers validate every target URL through `OutboundURLPolicy` before opening a connection.

| Option | Default | Behavior |
| :--- | :--- | :--- |
| `allowed_hosts` | Empty tuple | Explicit allowlist of permitted upstream hostnames. |
| `require_host_allowlist` | True | Rejects outbound calls unless allowed hosts are configured. |
| `allow_insecure_http` | False | Requires HTTPS URLs unless explicitly relaxed for local testing. |
| `allow_private_networks` | False | Blocks loopback, private, and link-local IP addresses after DNS lookup. |
| `follow_redirects` | False | Rejects HTTP 3xx redirects rather than following them to new hosts. |

Outbound URL checks block private IPs, redirects, and unlisted hosts by default. URLs carrying embedded credentials or fragments are also rejected, and DNS results are validated before connecting.

For local testing against localhost, relax `allow_insecure_http` and `allow_private_networks` only in your development configuration.

## Next Steps

- [Composition and Transforms](composition-and-transforms.md): Layer namespaces, renaming, caller visibility, versioning, and CodeMode over proxied or imported tools.
- [Multi-Transport Clients](multi-transport-client.md): Manage client transports, client groups, and client OAuth directly from Python.
- [Composition, Transforms, Proxy and OpenAPI Reference](../reference/composition-and-openapi.md): Full API signatures for proxies, OpenAPI import, and URL policies.

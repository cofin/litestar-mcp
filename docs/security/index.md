---
title: Security Model & Trust Boundaries
---

# Security and Operations

`litestar-mcp` runs tools, resources, prompts, and skills inside your Litestar application rather than in a separate sidecar. Every call passes through your authentication middleware, route guards, and dependency injection graph.

## Trust Model

Security separates into four distinct checks across every transport:

1. **Transport authentication**: Middleware, built-in OAuth 2.1, or stdio context verifies credentials and populates caller identity.
2. **Route and tool authorization**: Litestar guards and security policies decide whether the caller may invoke an endpoint or tool.
3. **Protocol state isolation**: Task records, MCP sessions, subscriptions, and agent sessions bind to the caller who created them.
4. **Domain object ownership**: Your dependencies and database queries verify that the caller owns the requested record or resource.

--8<-- "tools/docs/includes/diagram-auth-and-trust-boundaries.html"

!!! warning "Never trust caller identity from tool arguments"
    Treat tool arguments like `user_id`, `tenant_id`, `workspace_id`, or `file_path` as untrusted input. Always compare them against server-validated identity on the authenticated request or tool context.

## Transports

| Mode | Identity Source | Isolation Boundary |
| :--- | :--- | :--- |
| **Streamable HTTP** | Built-in OAuth, Litestar middleware, or `litestar-security` | Checks `allowed_origins` on browser calls, binds 2025-11-25 Mcp-Session-Id tokens in MCPSessionStore, gates GET /mcp SSE streams, and runs subscription_authorizer on resource subscriptions |
| **In-process stdio** | `MCPStdioContext` or CLI auth flags | Runs inside the local process; anonymous stdio has no shared owner ID |
| **HTTP-to-stdio bridge** | Bearer token or headers forwarded over HTTPS | Runs as an untrusted forwarder; all checks happen on the remote HTTP server |
| **Distributed tasks** | Caller snapshot or `principal_loader` in workers | Task records lock polling, updates, and cancellation to the creating owner |
| **Queued agent turns** | Caller snapshot serialized into the turn job | Session stores and SSE channels isolate history per owner and turn |
| **A2A endpoints** | Litestar auth middleware and A2A context builder | Validates tenant headers or paths inside the context builder and task store |

## Guides

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3><a href="oauth.md">OAuth 2.1</a></h3>
      <p>Protect MCP routes with built-in bearer verification, protected resource metadata, and an upstream PKCE proxy.</p>
    </div>
    <a href="oauth.md">OAuth 2.1 Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="authentication.md">Custom Auth</a></h3>
      <p>Bring your own Litestar ASGI middleware, JWT bearer auth, Google Cloud IAP assertions, or stdio identity.</p>
    </div>
    <a href="authentication.md">Authentication Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>litestar-security</h3>
      <p>Narrow MCP routes to specific mechanisms, publish protected resource metadata, and share security context with workers.</p>
    </div>
    <a href="litestar-security.md">litestar-security Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="authorization-and-scopes.md">Guards and Access Control</a></h3>
      <p>Enforce route guards, verify object ownership, confirm sensitive tool actions, and keep file arguments safe.</p>
    </div>
    <a href="authorization-and-scopes.md">Authorization Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="observability.md">Observability</a></h3>
      <p>Trace calls with OpenTelemetry, stack JSON-RPC middleware, stream logging/setLevel messages via MCPRequestContext.log, and validate before deploy.</p>
    </div>
    <a href="observability.md">Observability Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="deployment.md">Production Deployment</a></h3>
      <p>Scale across multiple web and worker replicas with shared Redis stores, ChannelsPlugin SSE, and external queue workers.</p>
    </div>
    <a href="deployment.md">Deployment Guide &rarr;</a>
  </div>
</div>

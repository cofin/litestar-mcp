---
title: OAuth 2.1, Middleware & Readiness API
---

# OAuth and Middleware API

API reference for OAuth 2.1 resource server authentication, token verifiers, upstream provider presets, the PKCE proxy, JSON-RPC dispatch middleware, and readiness checks.

For guides, see [OAuth 2.1](../security/oauth.md), [Authentication](../security/authentication.md), [Observability](../security/observability.md), and [Configuration](../learn/configuration.md).

## OAuth Configuration

::: litestar_mcp.mcp.auth.models.OAuthAuthConfig

::: litestar_mcp.mcp.auth.models.OAuthMetadataConfig

::: litestar_mcp.mcp.auth.models.ProtectedResourceMetadata

::: litestar_mcp.mcp.auth.models.VerifiedToken

::: litestar_mcp.mcp.auth.models.TokenVerificationError

## Token Verifiers

::: litestar_mcp.mcp.auth.verifiers.TokenVerifier

::: litestar_mcp.mcp.auth.verifiers.StaticTokenVerifier

::: litestar_mcp.mcp.auth.verifiers.IntrospectionTokenVerifier

::: litestar_mcp.mcp.auth.verifiers.TokenInfoVerifier

::: litestar_mcp.mcp.auth.verifiers.JWTVerifier

## Upstream Providers

::: litestar_mcp.mcp.auth.providers.UpstreamOAuthProviderConfig

::: litestar_mcp.mcp.auth.providers.google_oauth_provider

::: litestar_mcp.mcp.auth.providers.github_oauth_provider

::: litestar_mcp.mcp.auth.providers.oidc_provider

::: litestar_mcp.mcp.auth.providers.discover_oidc_provider

## OAuth Proxy and Routes

::: litestar_mcp.mcp.auth.proxy.OAuthProxyConfig

::: litestar_mcp.mcp.auth.proxy.OAuthProxyService

::: litestar_mcp.mcp.auth.proxy.OAuthProxyError

::: litestar_mcp.mcp.auth.routes.MCPOAuthMiddleware

::: litestar_mcp.mcp.auth.routes.authenticate_mcp_http_request

::: litestar_mcp.mcp.auth.routes.build_protected_resource_metadata_router

::: litestar_mcp.mcp.auth.routes.build_oauth_proxy_router

## JSON-RPC Middleware

::: litestar_mcp.core.jsonrpc.JSONRPCMiddleware

::: litestar_mcp.mcp.middleware.MCPMiddleware

::: litestar_mcp.mcp.middleware.ErrorHandlingMiddleware

::: litestar_mcp.mcp.middleware.TimingMiddleware

::: litestar_mcp.mcp.middleware.LoggingMiddleware

::: litestar_mcp.mcp.middleware.TelemetryMiddleware

::: litestar_mcp.mcp.middleware.ResponseCachingMiddleware

::: litestar_mcp.mcp.middleware.RateLimitingMiddleware

::: litestar_mcp.mcp.middleware.RetryMiddleware

## Readiness Validator

::: litestar_mcp.mcp.validator.ReadinessReport

::: litestar_mcp.mcp.validator.ValidationIssue

::: litestar_mcp.mcp.validator.validate_mcp_readiness

::: litestar_mcp.mcp.validator.validate_oauth_readiness

::: litestar_mcp.mcp.validator.validate_tool_catalog

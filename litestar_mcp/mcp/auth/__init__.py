"""OAuth 2.1 resource server, verifiers, and proxy support for Litestar MCP."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.mcp.auth.models import (
        OAuthAuthConfig as OAuthAuthConfig,
    )
    from litestar_mcp.mcp.auth.models import (
        OAuthMetadataConfig as OAuthMetadataConfig,
    )
    from litestar_mcp.mcp.auth.models import (
        ProtectedResourceMetadata as ProtectedResourceMetadata,
    )
    from litestar_mcp.mcp.auth.models import (
        TokenVerificationError as TokenVerificationError,
    )
    from litestar_mcp.mcp.auth.models import (
        VerifiedToken as VerifiedToken,
    )
    from litestar_mcp.mcp.auth.models import (
        build_www_authenticate_header as build_www_authenticate_header,
    )
    from litestar_mcp.mcp.auth.providers import (
        UpstreamOAuthProviderConfig as UpstreamOAuthProviderConfig,
    )
    from litestar_mcp.mcp.auth.providers import (
        discover_oidc_provider as discover_oidc_provider,
    )
    from litestar_mcp.mcp.auth.providers import (
        github_oauth_provider as github_oauth_provider,
    )
    from litestar_mcp.mcp.auth.providers import (
        google_oauth_provider as google_oauth_provider,
    )
    from litestar_mcp.mcp.auth.providers import (
        oidc_provider as oidc_provider,
    )
    from litestar_mcp.mcp.auth.proxy import (
        OAUTH_PROXY_STORE_NAME as OAUTH_PROXY_STORE_NAME,
    )
    from litestar_mcp.mcp.auth.proxy import (
        OAuthProxyConfig as OAuthProxyConfig,
    )
    from litestar_mcp.mcp.auth.proxy import (
        OAuthProxyError as OAuthProxyError,
    )
    from litestar_mcp.mcp.auth.proxy import (
        OAuthProxyService as OAuthProxyService,
    )
    from litestar_mcp.mcp.auth.proxy import (
        PendingAuthorization as PendingAuthorization,
    )
    from litestar_mcp.mcp.auth.proxy import (
        ProxyAuthCode as ProxyAuthCode,
    )
    from litestar_mcp.mcp.auth.proxy import (
        RegisteredClient as RegisteredClient,
    )
    from litestar_mcp.mcp.auth.routes import (
        MCPOAuthMiddleware as MCPOAuthMiddleware,
    )
    from litestar_mcp.mcp.auth.routes import (
        authenticate_mcp_http_request as authenticate_mcp_http_request,
    )
    from litestar_mcp.mcp.auth.routes import (
        build_oauth_proxy_router as build_oauth_proxy_router,
    )
    from litestar_mcp.mcp.auth.routes import (
        build_protected_resource_metadata_router as build_protected_resource_metadata_router,
    )
    from litestar_mcp.mcp.auth.security import (
        generate_pkce_pair as generate_pkce_pair,
    )
    from litestar_mcp.mcp.auth.security import (
        resolve_and_validate_url as resolve_and_validate_url,
    )
    from litestar_mcp.mcp.auth.security import (
        validate_outbound_url as validate_outbound_url,
    )
    from litestar_mcp.mcp.auth.security import (
        validate_redirect_uri as validate_redirect_uri,
    )
    from litestar_mcp.mcp.auth.security import (
        verify_pkce_s256 as verify_pkce_s256,
    )
    from litestar_mcp.mcp.auth.verifiers import (
        IntrospectionTokenVerifier as IntrospectionTokenVerifier,
    )
    from litestar_mcp.mcp.auth.verifiers import (
        JWTVerifier as JWTVerifier,
    )
    from litestar_mcp.mcp.auth.verifiers import (
        StaticTokenVerifier as StaticTokenVerifier,
    )
    from litestar_mcp.mcp.auth.verifiers import (
        TokenInfoVerifier as TokenInfoVerifier,
    )
    from litestar_mcp.mcp.auth.verifiers import (
        TokenVerifier as TokenVerifier,
    )

__all__ = (
    "OAUTH_PROXY_STORE_NAME",
    "IntrospectionTokenVerifier",
    "JWTVerifier",
    "MCPOAuthMiddleware",
    "OAuthAuthConfig",
    "OAuthMetadataConfig",
    "OAuthProxyConfig",
    "OAuthProxyError",
    "OAuthProxyService",
    "PendingAuthorization",
    "ProtectedResourceMetadata",
    "ProxyAuthCode",
    "RegisteredClient",
    "StaticTokenVerifier",
    "TokenInfoVerifier",
    "TokenVerificationError",
    "TokenVerifier",
    "UpstreamOAuthProviderConfig",
    "VerifiedToken",
    "authenticate_mcp_http_request",
    "build_oauth_proxy_router",
    "build_protected_resource_metadata_router",
    "build_www_authenticate_header",
    "discover_oidc_provider",
    "generate_pkce_pair",
    "github_oauth_provider",
    "google_oauth_provider",
    "oidc_provider",
    "resolve_and_validate_url",
    "validate_outbound_url",
    "validate_redirect_uri",
    "verify_pkce_s256",
)

_EXPORT_MODULE_MAP: "dict[str, str]" = {
    "OAuthAuthConfig": "litestar_mcp.mcp.auth.models",
    "OAuthMetadataConfig": "litestar_mcp.mcp.auth.models",
    "ProtectedResourceMetadata": "litestar_mcp.mcp.auth.models",
    "TokenVerificationError": "litestar_mcp.mcp.auth.models",
    "VerifiedToken": "litestar_mcp.mcp.auth.models",
    "build_www_authenticate_header": "litestar_mcp.mcp.auth.models",
    "UpstreamOAuthProviderConfig": "litestar_mcp.mcp.auth.providers",
    "discover_oidc_provider": "litestar_mcp.mcp.auth.providers",
    "github_oauth_provider": "litestar_mcp.mcp.auth.providers",
    "google_oauth_provider": "litestar_mcp.mcp.auth.providers",
    "oidc_provider": "litestar_mcp.mcp.auth.providers",
    "OAUTH_PROXY_STORE_NAME": "litestar_mcp.mcp.auth.proxy",
    "OAuthProxyConfig": "litestar_mcp.mcp.auth.proxy",
    "OAuthProxyError": "litestar_mcp.mcp.auth.proxy",
    "OAuthProxyService": "litestar_mcp.mcp.auth.proxy",
    "PendingAuthorization": "litestar_mcp.mcp.auth.proxy",
    "ProxyAuthCode": "litestar_mcp.mcp.auth.proxy",
    "RegisteredClient": "litestar_mcp.mcp.auth.proxy",
    "MCPOAuthMiddleware": "litestar_mcp.mcp.auth.routes",
    "authenticate_mcp_http_request": "litestar_mcp.mcp.auth.routes",
    "build_oauth_proxy_router": "litestar_mcp.mcp.auth.routes",
    "build_protected_resource_metadata_router": "litestar_mcp.mcp.auth.routes",
    "generate_pkce_pair": "litestar_mcp.mcp.auth.security",
    "resolve_and_validate_url": "litestar_mcp.mcp.auth.security",
    "validate_outbound_url": "litestar_mcp.mcp.auth.security",
    "validate_redirect_uri": "litestar_mcp.mcp.auth.security",
    "verify_pkce_s256": "litestar_mcp.mcp.auth.security",
    "IntrospectionTokenVerifier": "litestar_mcp.mcp.auth.verifiers",
    "JWTVerifier": "litestar_mcp.mcp.auth.verifiers",
    "StaticTokenVerifier": "litestar_mcp.mcp.auth.verifiers",
    "TokenInfoVerifier": "litestar_mcp.mcp.auth.verifiers",
    "TokenVerifier": "litestar_mcp.mcp.auth.verifiers",
}


def __getattr__(name: "str") -> "Any":
    """Lazily resolve public OAuth 2.1 exports on first attribute access."""
    module_path = _EXPORT_MODULE_MAP.get(name)
    if module_path is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    module = importlib.import_module(module_path)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> "list[str]":
    """Return available module attributes including lazy exports."""
    return sorted({*globals(), *__all__})

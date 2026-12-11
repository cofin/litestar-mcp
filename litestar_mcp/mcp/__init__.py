"""Model Context Protocol plugin, transports, and CLI."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.mcp.auth import (
        IntrospectionTokenVerifier as IntrospectionTokenVerifier,
    )
    from litestar_mcp.mcp.auth import (
        JWTVerifier as JWTVerifier,
    )
    from litestar_mcp.mcp.auth import (
        MCPOAuthMiddleware as MCPOAuthMiddleware,
    )
    from litestar_mcp.mcp.auth import (
        OAuthAuthConfig as OAuthAuthConfig,
    )
    from litestar_mcp.mcp.auth import (
        OAuthMetadataConfig as OAuthMetadataConfig,
    )
    from litestar_mcp.mcp.auth import (
        OAuthProxyConfig as OAuthProxyConfig,
    )
    from litestar_mcp.mcp.auth import (
        OAuthProxyService as OAuthProxyService,
    )
    from litestar_mcp.mcp.auth import (
        ProtectedResourceMetadata as ProtectedResourceMetadata,
    )
    from litestar_mcp.mcp.auth import (
        StaticTokenVerifier as StaticTokenVerifier,
    )
    from litestar_mcp.mcp.auth import (
        TokenVerificationError as TokenVerificationError,
    )
    from litestar_mcp.mcp.auth import (
        TokenVerifier as TokenVerifier,
    )
    from litestar_mcp.mcp.auth import (
        UpstreamOAuthProviderConfig as UpstreamOAuthProviderConfig,
    )
    from litestar_mcp.mcp.auth import (
        VerifiedToken as VerifiedToken,
    )
    from litestar_mcp.mcp.auth import (
        discover_oidc_provider as discover_oidc_provider,
    )
    from litestar_mcp.mcp.auth import (
        github_oauth_provider as github_oauth_provider,
    )
    from litestar_mcp.mcp.auth import (
        google_oauth_provider as google_oauth_provider,
    )
    from litestar_mcp.mcp.auth import (
        oidc_provider as oidc_provider,
    )
    from litestar_mcp.mcp.content import PromptMessage as PromptMessage
    from litestar_mcp.mcp.middleware import (
        MCP_CACHE_STORE_NAME as MCP_CACHE_STORE_NAME,
    )
    from litestar_mcp.mcp.middleware import (
        ErrorHandlingMiddleware as ErrorHandlingMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        LoggingMiddleware as LoggingMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        MCPMiddleware as MCPMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        RateLimitingMiddleware as RateLimitingMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        ResponseCachingMiddleware as ResponseCachingMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        RetryMiddleware as RetryMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        TelemetryMiddleware as TelemetryMiddleware,
    )
    from litestar_mcp.mcp.middleware import (
        TimingMiddleware as TimingMiddleware,
    )
    from litestar_mcp.mcp.prompt_controller import PromptController as PromptController
    from litestar_mcp.mcp.prompt_controller import prompt as prompt
    from litestar_mcp.mcp.skill_controller import SkillController as SkillController
    from litestar_mcp.mcp.validator import (
        ReadinessReport as ReadinessReport,
    )
    from litestar_mcp.mcp.validator import (
        ValidationIssue as ValidationIssue,
    )
    from litestar_mcp.mcp.validator import (
        validate_mcp_readiness as validate_mcp_readiness,
    )
    from litestar_mcp.mcp.validator import (
        validate_oauth_readiness as validate_oauth_readiness,
    )
    from litestar_mcp.mcp.validator import (
        validate_tool_catalog as validate_tool_catalog,
    )

__all__ = (
    "MCP_CACHE_STORE_NAME",
    "ErrorHandlingMiddleware",
    "IntrospectionTokenVerifier",
    "JWTVerifier",
    "LoggingMiddleware",
    "MCPMiddleware",
    "MCPOAuthMiddleware",
    "OAuthAuthConfig",
    "OAuthMetadataConfig",
    "OAuthProxyConfig",
    "OAuthProxyService",
    "PromptController",
    "PromptMessage",
    "ProtectedResourceMetadata",
    "RateLimitingMiddleware",
    "ReadinessReport",
    "ResponseCachingMiddleware",
    "RetryMiddleware",
    "SkillController",
    "StaticTokenVerifier",
    "TelemetryMiddleware",
    "TimingMiddleware",
    "TokenVerificationError",
    "TokenVerifier",
    "UpstreamOAuthProviderConfig",
    "ValidationIssue",
    "VerifiedToken",
    "discover_oidc_provider",
    "github_oauth_provider",
    "google_oauth_provider",
    "oidc_provider",
    "prompt",
    "validate_mcp_readiness",
    "validate_oauth_readiness",
    "validate_tool_catalog",
)

_EXPORT_MODULE_MAP = {
    "ErrorHandlingMiddleware": "litestar_mcp.mcp.middleware",
    "IntrospectionTokenVerifier": "litestar_mcp.mcp.auth",
    "JWTVerifier": "litestar_mcp.mcp.auth",
    "LoggingMiddleware": "litestar_mcp.mcp.middleware",
    "MCPMiddleware": "litestar_mcp.mcp.middleware",
    "MCPOAuthMiddleware": "litestar_mcp.mcp.auth",
    "MCP_CACHE_STORE_NAME": "litestar_mcp.mcp.middleware",
    "OAuthAuthConfig": "litestar_mcp.mcp.auth",
    "OAuthMetadataConfig": "litestar_mcp.mcp.auth",
    "OAuthProxyConfig": "litestar_mcp.mcp.auth",
    "OAuthProxyService": "litestar_mcp.mcp.auth",
    "PromptMessage": "litestar_mcp.mcp.content",
    "PromptController": "litestar_mcp.mcp.prompt_controller",
    "ProtectedResourceMetadata": "litestar_mcp.mcp.auth",
    "RateLimitingMiddleware": "litestar_mcp.mcp.middleware",
    "ReadinessReport": "litestar_mcp.mcp.validator",
    "ResponseCachingMiddleware": "litestar_mcp.mcp.middleware",
    "RetryMiddleware": "litestar_mcp.mcp.middleware",
    "prompt": "litestar_mcp.mcp.prompt_controller",
    "SkillController": "litestar_mcp.mcp.skill_controller",
    "StaticTokenVerifier": "litestar_mcp.mcp.auth",
    "TelemetryMiddleware": "litestar_mcp.mcp.middleware",
    "TimingMiddleware": "litestar_mcp.mcp.middleware",
    "TokenVerificationError": "litestar_mcp.mcp.auth",
    "TokenVerifier": "litestar_mcp.mcp.auth",
    "UpstreamOAuthProviderConfig": "litestar_mcp.mcp.auth",
    "ValidationIssue": "litestar_mcp.mcp.validator",
    "VerifiedToken": "litestar_mcp.mcp.auth",
    "discover_oidc_provider": "litestar_mcp.mcp.auth",
    "github_oauth_provider": "litestar_mcp.mcp.auth",
    "google_oauth_provider": "litestar_mcp.mcp.auth",
    "oidc_provider": "litestar_mcp.mcp.auth",
    "validate_mcp_readiness": "litestar_mcp.mcp.validator",
    "validate_oauth_readiness": "litestar_mcp.mcp.validator",
    "validate_tool_catalog": "litestar_mcp.mcp.validator",
}


def __getattr__(name: str) -> Any:
    module_path = _EXPORT_MODULE_MAP.get(name)
    if module_path is not None:
        module = importlib.import_module(module_path)
        return getattr(module, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})

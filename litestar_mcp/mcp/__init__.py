"""Model Context Protocol plugin, transports, and CLI."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.mcp._network import (
        OutboundURLPolicy as OutboundURLPolicy,
    )
    from litestar_mcp.mcp._network import (
        URLPolicyError as URLPolicyError,
    )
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
        TokenInfoVerifier as TokenInfoVerifier,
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
    from litestar_mcp.mcp.codemode import (
        CodeMode as CodeMode,
    )
    from litestar_mcp.mcp.codemode import (
        CodeModeConfig as CodeModeConfig,
    )
    from litestar_mcp.mcp.codemode import (
        CodeModeError as CodeModeError,
    )
    from litestar_mcp.mcp.completions import (
        CompletionArgument as CompletionArgument,
    )
    from litestar_mcp.mcp.completions import (
        CompletionContext as CompletionContext,
    )
    from litestar_mcp.mcp.completions import (
        CompletionRef as CompletionRef,
    )
    from litestar_mcp.mcp.completions import (
        CompletionRegistration as CompletionRegistration,
    )
    from litestar_mcp.mcp.completions import (
        CompletionRegistry as CompletionRegistry,
    )
    from litestar_mcp.mcp.completions import (
        CompletionResult as CompletionResult,
    )
    from litestar_mcp.mcp.completions import (
        mcp_completion as mcp_completion,
    )
    from litestar_mcp.mcp.content import PromptMessage as PromptMessage
    from litestar_mcp.mcp.elicitation import (
        Elicit as Elicit,
    )
    from litestar_mcp.mcp.elicitation import (
        ElicitationDeclinedError as ElicitationDeclinedError,
    )
    from litestar_mcp.mcp.elicitation import (
        ElicitationResponse as ElicitationResponse,
    )
    from litestar_mcp.mcp.elicitation import (
        Resolve as Resolve,
    )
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
    from litestar_mcp.mcp.openapi_import import (
        OpenAPIImportConfig as OpenAPIImportConfig,
    )
    from litestar_mcp.mcp.openapi_import import (
        OpenAPIProvider as OpenAPIProvider,
    )
    from litestar_mcp.mcp.openapi_import import (
        import_openapi as import_openapi,
    )
    from litestar_mcp.mcp.prompt_controller import PromptController as PromptController
    from litestar_mcp.mcp.prompt_controller import prompt as prompt
    from litestar_mcp.mcp.providers import (
        LocalProvider as LocalProvider,
    )
    from litestar_mcp.mcp.providers import (
        MountedServerProvider as MountedServerProvider,
    )
    from litestar_mcp.mcp.providers import (
        PromptDescriptor as PromptDescriptor,
    )
    from litestar_mcp.mcp.providers import (
        Provider as Provider,
    )
    from litestar_mcp.mcp.providers import (
        ProxyProvider as ProxyProvider,
    )
    from litestar_mcp.mcp.providers import (
        ResourceDescriptor as ResourceDescriptor,
    )
    from litestar_mcp.mcp.providers import (
        ResourceTemplateDescriptor as ResourceTemplateDescriptor,
    )
    from litestar_mcp.mcp.providers import (
        ScopedProvider as ScopedProvider,
    )
    from litestar_mcp.mcp.providers import (
        ToolDescriptor as ToolDescriptor,
    )
    from litestar_mcp.mcp.proxy import (
        HeaderForwardingPolicy as HeaderForwardingPolicy,
    )
    from litestar_mcp.mcp.proxy import (
        ProxyConfig as ProxyConfig,
    )
    from litestar_mcp.mcp.proxy import (
        create_proxy as create_proxy,
    )
    from litestar_mcp.mcp.skill_controller import SkillController as SkillController
    from litestar_mcp.mcp.transforms import (
        Namespace as Namespace,
    )
    from litestar_mcp.mcp.transforms import (
        PipelineCatalog as PipelineCatalog,
    )
    from litestar_mcp.mcp.transforms import (
        ToolTransform as ToolTransform,
    )
    from litestar_mcp.mcp.transforms import (
        Transform as Transform,
    )
    from litestar_mcp.mcp.transforms import (
        VersionFilter as VersionFilter,
    )
    from litestar_mcp.mcp.transforms import (
        Visibility as Visibility,
    )
    from litestar_mcp.mcp.transports import (
        ClientGroup as ClientGroup,
    )
    from litestar_mcp.mcp.transports import (
        LegacySSEClientTransport as LegacySSEClientTransport,
    )
    from litestar_mcp.mcp.transports import (
        MCPClientTransport as MCPClientTransport,
    )
    from litestar_mcp.mcp.transports import (
        OAuthClientConfig as OAuthClientConfig,
    )
    from litestar_mcp.mcp.transports import (
        OAuthClientProvider as OAuthClientProvider,
    )
    from litestar_mcp.mcp.transports import (
        StdioClientTransport as StdioClientTransport,
    )
    from litestar_mcp.mcp.transports import (
        StreamableHTTPTransport as StreamableHTTPTransport,
    )
    from litestar_mcp.mcp.transports import (
        load_client_group as load_client_group,
    )
    from litestar_mcp.mcp.transports import (
        load_mcp_servers_config as load_mcp_servers_config,
    )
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
    "ClientGroup",
    "CodeMode",
    "CodeModeConfig",
    "CodeModeError",
    "CompletionArgument",
    "CompletionContext",
    "CompletionRef",
    "CompletionRegistration",
    "CompletionRegistry",
    "CompletionResult",
    "Elicit",
    "ElicitationDeclinedError",
    "ElicitationResponse",
    "ErrorHandlingMiddleware",
    "HeaderForwardingPolicy",
    "IntrospectionTokenVerifier",
    "JWTVerifier",
    "LegacySSEClientTransport",
    "LocalProvider",
    "LoggingMiddleware",
    "MCPClientTransport",
    "MCPMiddleware",
    "MCPOAuthMiddleware",
    "MountedServerProvider",
    "Namespace",
    "OAuthAuthConfig",
    "OAuthClientConfig",
    "OAuthClientProvider",
    "OAuthMetadataConfig",
    "OAuthProxyConfig",
    "OAuthProxyService",
    "OpenAPIImportConfig",
    "OpenAPIProvider",
    "OutboundURLPolicy",
    "PipelineCatalog",
    "PromptController",
    "PromptDescriptor",
    "PromptMessage",
    "ProtectedResourceMetadata",
    "Provider",
    "ProxyConfig",
    "ProxyProvider",
    "RateLimitingMiddleware",
    "ReadinessReport",
    "Resolve",
    "ResourceDescriptor",
    "ResourceTemplateDescriptor",
    "ResponseCachingMiddleware",
    "RetryMiddleware",
    "ScopedProvider",
    "SkillController",
    "StaticTokenVerifier",
    "StdioClientTransport",
    "StreamableHTTPTransport",
    "TelemetryMiddleware",
    "TimingMiddleware",
    "TokenInfoVerifier",
    "TokenVerificationError",
    "TokenVerifier",
    "ToolDescriptor",
    "ToolTransform",
    "Transform",
    "URLPolicyError",
    "UpstreamOAuthProviderConfig",
    "ValidationIssue",
    "VerifiedToken",
    "VersionFilter",
    "Visibility",
    "create_proxy",
    "discover_oidc_provider",
    "github_oauth_provider",
    "google_oauth_provider",
    "import_openapi",
    "load_client_group",
    "load_mcp_servers_config",
    "mcp_completion",
    "oidc_provider",
    "prompt",
    "validate_mcp_readiness",
    "validate_oauth_readiness",
    "validate_tool_catalog",
)

_EXPORT_MODULE_MAP: dict[str, str] = {
    "ClientGroup": "litestar_mcp.mcp.transports",
    "CodeMode": "litestar_mcp.mcp.codemode",
    "CodeModeConfig": "litestar_mcp.mcp.codemode",
    "CodeModeError": "litestar_mcp.mcp.codemode",
    "CompletionArgument": "litestar_mcp.mcp.completions",
    "CompletionContext": "litestar_mcp.mcp.completions",
    "CompletionRef": "litestar_mcp.mcp.completions",
    "CompletionRegistration": "litestar_mcp.mcp.completions",
    "CompletionRegistry": "litestar_mcp.mcp.completions",
    "CompletionResult": "litestar_mcp.mcp.completions",
    "Elicit": "litestar_mcp.mcp.elicitation",
    "ElicitationDeclinedError": "litestar_mcp.mcp.elicitation",
    "ElicitationResponse": "litestar_mcp.mcp.elicitation",
    "ErrorHandlingMiddleware": "litestar_mcp.mcp.middleware",
    "HeaderForwardingPolicy": "litestar_mcp.mcp.proxy",
    "IntrospectionTokenVerifier": "litestar_mcp.mcp.auth",
    "JWTVerifier": "litestar_mcp.mcp.auth",
    "LegacySSEClientTransport": "litestar_mcp.mcp.transports",
    "LocalProvider": "litestar_mcp.mcp.providers",
    "LoggingMiddleware": "litestar_mcp.mcp.middleware",
    "MCPClientTransport": "litestar_mcp.mcp.transports",
    "MCPMiddleware": "litestar_mcp.mcp.middleware",
    "MCPOAuthMiddleware": "litestar_mcp.mcp.auth",
    "MCP_CACHE_STORE_NAME": "litestar_mcp.mcp.middleware",
    "MountedServerProvider": "litestar_mcp.mcp.providers",
    "Namespace": "litestar_mcp.mcp.transforms",
    "OAuthAuthConfig": "litestar_mcp.mcp.auth",
    "OAuthClientConfig": "litestar_mcp.mcp.transports",
    "OAuthClientProvider": "litestar_mcp.mcp.transports",
    "OAuthMetadataConfig": "litestar_mcp.mcp.auth",
    "OAuthProxyConfig": "litestar_mcp.mcp.auth",
    "OAuthProxyService": "litestar_mcp.mcp.auth",
    "OpenAPIImportConfig": "litestar_mcp.mcp.openapi_import",
    "OpenAPIProvider": "litestar_mcp.mcp.openapi_import",
    "OutboundURLPolicy": "litestar_mcp.mcp._network",
    "PipelineCatalog": "litestar_mcp.mcp.transforms",
    "PromptController": "litestar_mcp.mcp.prompt_controller",
    "PromptDescriptor": "litestar_mcp.mcp.providers",
    "PromptMessage": "litestar_mcp.mcp.content",
    "ProtectedResourceMetadata": "litestar_mcp.mcp.auth",
    "Provider": "litestar_mcp.mcp.providers",
    "ProxyConfig": "litestar_mcp.mcp.proxy",
    "ProxyProvider": "litestar_mcp.mcp.providers",
    "RateLimitingMiddleware": "litestar_mcp.mcp.middleware",
    "ReadinessReport": "litestar_mcp.mcp.validator",
    "ResourceDescriptor": "litestar_mcp.mcp.providers",
    "ResourceTemplateDescriptor": "litestar_mcp.mcp.providers",
    "Resolve": "litestar_mcp.mcp.elicitation",
    "ResponseCachingMiddleware": "litestar_mcp.mcp.middleware",
    "RetryMiddleware": "litestar_mcp.mcp.middleware",
    "ScopedProvider": "litestar_mcp.mcp.providers",
    "SkillController": "litestar_mcp.mcp.skill_controller",
    "StaticTokenVerifier": "litestar_mcp.mcp.auth",
    "StdioClientTransport": "litestar_mcp.mcp.transports",
    "StreamableHTTPTransport": "litestar_mcp.mcp.transports",
    "TelemetryMiddleware": "litestar_mcp.mcp.middleware",
    "TimingMiddleware": "litestar_mcp.mcp.middleware",
    "TokenVerificationError": "litestar_mcp.mcp.auth",
    "TokenInfoVerifier": "litestar_mcp.mcp.auth",
    "TokenVerifier": "litestar_mcp.mcp.auth",
    "ToolDescriptor": "litestar_mcp.mcp.providers",
    "ToolTransform": "litestar_mcp.mcp.transforms",
    "Transform": "litestar_mcp.mcp.transforms",
    "URLPolicyError": "litestar_mcp.mcp._network",
    "UpstreamOAuthProviderConfig": "litestar_mcp.mcp.auth",
    "ValidationIssue": "litestar_mcp.mcp.validator",
    "VerifiedToken": "litestar_mcp.mcp.auth",
    "VersionFilter": "litestar_mcp.mcp.transforms",
    "Visibility": "litestar_mcp.mcp.transforms",
    "create_proxy": "litestar_mcp.mcp.proxy",
    "discover_oidc_provider": "litestar_mcp.mcp.auth",
    "github_oauth_provider": "litestar_mcp.mcp.auth",
    "google_oauth_provider": "litestar_mcp.mcp.auth",
    "import_openapi": "litestar_mcp.mcp.openapi_import",
    "load_client_group": "litestar_mcp.mcp.transports",
    "load_mcp_servers_config": "litestar_mcp.mcp.transports",
    "mcp_completion": "litestar_mcp.mcp.completions",
    "oidc_provider": "litestar_mcp.mcp.auth",
    "prompt": "litestar_mcp.mcp.prompt_controller",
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

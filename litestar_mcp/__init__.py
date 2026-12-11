"""Litestar Model Context Protocol Integration Plugin.

A lightweight plugin that exposes Litestar routes as MCP tools, resources,
and prompts via JSON-RPC 2.0 over Streamable HTTP. Mark a route handler by
passing ``mcp_tool="name"``, ``mcp_resource="name"``, or
``mcp_prompt="name"`` directly to the Litestar decorator — Litestar funnels
unknown kwargs into ``handler.opt`` automatically, so no ``opt={...}``
wrapper or ``@mcp_tool`` / ``@mcp_resource`` / ``@mcp_prompt`` second
decorator is needed. The stacked decorator form is retained for parity
(useful when you need an explicit ``input_schema`` / ``output_schema``,
``annotations``, ``scopes``, or task/MRTR policy) but the kwarg form is the
recommended approach. Standalone prompts not bound to a route handler can
also be registered via ``LitestarMCP(prompts=[...])`` after decoration with
``@mcp_prompt``. ``A2AConfig`` and ``LitestarA2A`` resolve lazily from
``litestar_mcp.a2a`` so importing ``litestar_mcp`` never imports ``a2a-sdk``.
``ACPConfig`` and ``LitestarACP`` resolve lazily from ``litestar_mcp.acp`` so
importing ``litestar_mcp`` never imports ``litestar_mcp.acp`` or ``websockets``.
"""

import importlib
from typing import TYPE_CHECKING, Any

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.core.exceptions import (
    BridgeConnectionError,
    BridgeMessageTooLargeError,
    LitestarMCPError,
    MissingDependencyError,
)
from litestar_mcp.core.tools import Tool, tool
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.config import (
    SUPPORTED_PROTOCOL_VERSIONS,
    AfterToolCallHook,
    BeforeToolCallHook,
    MCPConfig,
    MCPOptKeys,
    MCPRequestStateConfig,
    MCPSkillsConfig,
    MCPTaskConfig,
)
from litestar_mcp.mcp.content import (
    MCPBlobResource,
    MCPInputRequiredResult,
    MCPResourceLink,
    MCPToolResult,
    PromptMessage,
)
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.prompt_controller import PromptController, prompt
from litestar_mcp.mcp.request_state import MCPRequestStateStore, RedisRequestStateStore, RequestStateRecord
from litestar_mcp.mcp.routes import MCPController
from litestar_mcp.mcp.service import MCPRequestContext, confirm_tool_call, get_mcp_request_context
from litestar_mcp.mcp.skill_controller import SkillController
from litestar_mcp.mcp.skills import (
    FilesystemSkillSource,
    Skill,
    SkillCatalog,
    SkillFile,
    SkillIntegrityError,
    SkillSource,
)
from litestar_mcp.mcp.stdio import MCPStdioContext
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_EXTENSION,
    A2UI_MIME_TYPE,
    A2UIConfig,
    a2ui_tool_meta,
    a2ui_tool_result,
)
from litestar_mcp.utils import mcp_prompt, mcp_resource, mcp_tool, validate_tool_descriptions

if TYPE_CHECKING:
    from litestar_mcp.a2a import A2AConfig as A2AConfig
    from litestar_mcp.a2a import LitestarA2A as LitestarA2A
    from litestar_mcp.acp import ACPConfig as ACPConfig
    from litestar_mcp.acp import LitestarACP as LitestarACP
    from litestar_mcp.mcp.auth import (
        IntrospectionTokenVerifier as IntrospectionTokenVerifier,
    )
    from litestar_mcp.mcp.auth import (
        JWTVerifier as JWTVerifier,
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
        ProtectedResourceMetadata as ProtectedResourceMetadata,
    )
    from litestar_mcp.mcp.auth import (
        StaticTokenVerifier as StaticTokenVerifier,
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
    from litestar_mcp.mcp.ui.aistudio import (
        export_aistudio_project as export_aistudio_project,
    )
    from litestar_mcp.mcp.ui.builder import (
        UISurface as UISurface,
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

__all__ = (
    "A2UI_EXTENSION",
    "A2UI_MIME_TYPE",
    "MCP",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "A2UIConfig",
    "AfterToolCallHook",
    "BeforeToolCallHook",
    "BridgeConnectionError",
    "BridgeMessageTooLargeError",
    "ErrorHandlingMiddleware",
    "FilesystemSkillSource",
    "IntrospectionTokenVerifier",
    "JWTVerifier",
    "LitestarMCP",
    "LitestarMCPError",
    "LoggingMiddleware",
    "MCPBlobResource",
    "MCPConfig",
    "MCPController",
    "MCPInputRequiredResult",
    "MCPMiddleware",
    "MCPOptKeys",
    "MCPRequestContext",
    "MCPRequestStateConfig",
    "MCPRequestStateStore",
    "MCPResourceLink",
    "MCPSkillsConfig",
    "MCPStdioContext",
    "MCPTaskConfig",
    "MCPToolResult",
    "MissingDependencyError",
    "OAuthAuthConfig",
    "OAuthMetadataConfig",
    "OAuthProxyConfig",
    "PromptController",
    "PromptMessage",
    "ProtectedResourceMetadata",
    "RateLimitingMiddleware",
    "ReadinessReport",
    "RedisRequestStateStore",
    "RequestStateRecord",
    "ResponseCachingMiddleware",
    "RetryMiddleware",
    "Skill",
    "SkillCatalog",
    "SkillController",
    "SkillFile",
    "SkillIntegrityError",
    "SkillSource",
    "StaticTokenVerifier",
    "TelemetryMiddleware",
    "TimingMiddleware",
    "TokenVerifier",
    "Tool",
    "UISurface",
    "UpstreamOAuthProviderConfig",
    "ValidationIssue",
    "VerifiedToken",
    "__version__",
    "a2ui_tool_meta",
    "a2ui_tool_result",
    "confirm_tool_call",
    "export_aistudio_project",
    "get_mcp_request_context",
    "mcp_prompt",
    "mcp_resource",
    "mcp_tool",
    "prompt",
    "tool",
    "validate_mcp_readiness",
    "validate_tool_descriptions",
)

_EXPORT_MODULE_MAP: dict[str, str] = {
    "A2AConfig": "litestar_mcp.a2a",
    "LitestarA2A": "litestar_mcp.a2a",
    "ACPConfig": "litestar_mcp.acp",
    "LitestarACP": "litestar_mcp.acp",
    "IntrospectionTokenVerifier": "litestar_mcp.mcp.auth",
    "JWTVerifier": "litestar_mcp.mcp.auth",
    "OAuthAuthConfig": "litestar_mcp.mcp.auth",
    "OAuthMetadataConfig": "litestar_mcp.mcp.auth",
    "OAuthProxyConfig": "litestar_mcp.mcp.auth",
    "ProtectedResourceMetadata": "litestar_mcp.mcp.auth",
    "StaticTokenVerifier": "litestar_mcp.mcp.auth",
    "TokenVerifier": "litestar_mcp.mcp.auth",
    "UpstreamOAuthProviderConfig": "litestar_mcp.mcp.auth",
    "VerifiedToken": "litestar_mcp.mcp.auth",
    "ErrorHandlingMiddleware": "litestar_mcp.mcp.middleware",
    "LoggingMiddleware": "litestar_mcp.mcp.middleware",
    "MCPMiddleware": "litestar_mcp.mcp.middleware",
    "RateLimitingMiddleware": "litestar_mcp.mcp.middleware",
    "ResponseCachingMiddleware": "litestar_mcp.mcp.middleware",
    "RetryMiddleware": "litestar_mcp.mcp.middleware",
    "TelemetryMiddleware": "litestar_mcp.mcp.middleware",
    "TimingMiddleware": "litestar_mcp.mcp.middleware",
    "ReadinessReport": "litestar_mcp.mcp.validator",
    "ValidationIssue": "litestar_mcp.mcp.validator",
    "validate_mcp_readiness": "litestar_mcp.mcp.validator",
    "UISurface": "litestar_mcp.mcp.ui.builder",
    "export_aistudio_project": "litestar_mcp.mcp.ui.aistudio",
}


def __getattr__(name: str) -> Any:
    if module_path := _EXPORT_MODULE_MAP.get(name):
        module = importlib.import_module(module_path)
        return getattr(module, name)
    if name == "agent":
        return importlib.import_module("litestar_mcp.agent")
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals(), *_EXPORT_MODULE_MAP, "agent"})

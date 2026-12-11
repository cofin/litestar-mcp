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
from litestar_mcp.utils import mcp_prompt, mcp_resource, mcp_tool, validate_tool_descriptions

if TYPE_CHECKING:
    from litestar_mcp.a2a import A2AConfig as A2AConfig
    from litestar_mcp.a2a import LitestarA2A as LitestarA2A
    from litestar_mcp.acp import ACPConfig as ACPConfig
    from litestar_mcp.acp import LitestarACP as LitestarACP

__all__ = (
    "MCP",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "AfterToolCallHook",
    "BeforeToolCallHook",
    "BridgeConnectionError",
    "BridgeMessageTooLargeError",
    "FilesystemSkillSource",
    "LitestarMCP",
    "LitestarMCPError",
    "MCPBlobResource",
    "MCPConfig",
    "MCPController",
    "MCPInputRequiredResult",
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
    "PromptController",
    "PromptMessage",
    "RedisRequestStateStore",
    "RequestStateRecord",
    "Skill",
    "SkillCatalog",
    "SkillController",
    "SkillFile",
    "SkillIntegrityError",
    "SkillSource",
    "Tool",
    "__version__",
    "confirm_tool_call",
    "get_mcp_request_context",
    "mcp_prompt",
    "mcp_resource",
    "mcp_tool",
    "prompt",
    "tool",
    "validate_tool_descriptions",
)

_A2A_EXPORTS = frozenset({"A2AConfig", "LitestarA2A"})
_ACP_EXPORTS = frozenset({"ACPConfig", "LitestarACP"})


def __getattr__(name: str) -> Any:
    if name in _A2A_EXPORTS:
        from litestar_mcp import a2a

        return getattr(a2a, name)
    if name in _ACP_EXPORTS:
        from litestar_mcp import acp

        return getattr(acp, name)
    if name == "agent":
        import litestar_mcp.agent as agent_mod

        return agent_mod
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals(), *_A2A_EXPORTS, *_ACP_EXPORTS, "agent"})

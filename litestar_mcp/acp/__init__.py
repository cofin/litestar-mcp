"""Agent Client Protocol (ACP) support for Litestar."""

from litestar_mcp.acp.bridge import run_acp_bridge, run_acp_ws_bridge
from litestar_mcp.acp.client import ACPClient
from litestar_mcp.acp.config import ACPConfig, ACPMCPServerPolicy
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.handlers import (
    FilesystemHandler,
    SubprocessTerminalHandler,
    TerminalExitResult,
    TerminalHandler,
    TerminalOutputResult,
    WorkspaceFilesystemHandler,
)
from litestar_mcp.acp.models import ACP_PROTOCOL_VERSION, ACPError
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.acp.proxy import ACPProxyConfig, ACPProxyController, create_acp_proxy_controller
from litestar_mcp.acp.service import ACPService
from litestar_mcp.acp.sessions import ACPSessionIndex, ACPSessionMetadata
from litestar_mcp.acp.stdio import ACPStdioContext, run_acp_stdio, run_acp_stdio_async

__all__ = (
    "ACP_PROTOCOL_VERSION",
    "ACPClient",
    "ACPConfig",
    "ACPConnection",
    "ACPError",
    "ACPMCPServerPolicy",
    "ACPProxyConfig",
    "ACPProxyController",
    "ACPService",
    "ACPSessionIndex",
    "ACPSessionMetadata",
    "ACPStdioContext",
    "FilesystemHandler",
    "LitestarACP",
    "SubprocessTerminalHandler",
    "TerminalExitResult",
    "TerminalHandler",
    "TerminalOutputResult",
    "WorkspaceFilesystemHandler",
    "create_acp_proxy_controller",
    "run_acp_bridge",
    "run_acp_stdio",
    "run_acp_stdio_async",
    "run_acp_ws_bridge",
)

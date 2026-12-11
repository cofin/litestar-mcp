"""Multi-transport outbound MCP client implementations and shared protocol."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.mcp.transports.base import (
        BaseMCPClientTransport as BaseMCPClientTransport,
    )
    from litestar_mcp.mcp.transports.base import (
        MCPClientTransport as MCPClientTransport,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        MCPClientConfigPolicy as MCPClientConfigPolicy,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        MCPClientServerConfig as MCPClientServerConfig,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        MCPServersConfig as MCPServersConfig,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        build_transports_from_config as build_transports_from_config,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        load_client_group as load_client_group,
    )
    from litestar_mcp.mcp.transports.config_loader import (
        load_mcp_servers_config as load_mcp_servers_config,
    )
    from litestar_mcp.mcp.transports.group import (
        ClientGroup as ClientGroup,
    )
    from litestar_mcp.mcp.transports.group import (
        ToolNamespaceCollisionError as ToolNamespaceCollisionError,
    )
    from litestar_mcp.mcp.transports.legacy_sse import (
        LegacySSEClientTransport as LegacySSEClientTransport,
    )
    from litestar_mcp.mcp.transports.oauth import (
        LitestarStoreOAuthTokenStorage as LitestarStoreOAuthTokenStorage,
    )
    from litestar_mcp.mcp.transports.oauth import (
        MemoryOAuthTokenStorage as MemoryOAuthTokenStorage,
    )
    from litestar_mcp.mcp.transports.oauth import (
        OAuthClientConfig as OAuthClientConfig,
    )
    from litestar_mcp.mcp.transports.oauth import (
        OAuthClientError as OAuthClientError,
    )
    from litestar_mcp.mcp.transports.oauth import (
        OAuthClientProvider as OAuthClientProvider,
    )
    from litestar_mcp.mcp.transports.oauth import (
        OAuthTokenSet as OAuthTokenSet,
    )
    from litestar_mcp.mcp.transports.oauth import (
        OAuthTokenStorage as OAuthTokenStorage,
    )
    from litestar_mcp.mcp.transports.stdio import (
        StdioClientTransport as StdioClientTransport,
    )
    from litestar_mcp.mcp.transports.stdio import (
        StdioServerCommandPolicy as StdioServerCommandPolicy,
    )
    from litestar_mcp.mcp.transports.streamable_http import (
        StreamableHTTPTransport as StreamableHTTPTransport,
    )

__all__ = (
    "BaseMCPClientTransport",
    "ClientGroup",
    "LegacySSEClientTransport",
    "LitestarStoreOAuthTokenStorage",
    "MCPClientConfigPolicy",
    "MCPClientServerConfig",
    "MCPClientTransport",
    "MCPServersConfig",
    "MemoryOAuthTokenStorage",
    "OAuthClientConfig",
    "OAuthClientError",
    "OAuthClientProvider",
    "OAuthTokenSet",
    "OAuthTokenStorage",
    "StdioClientTransport",
    "StdioServerCommandPolicy",
    "StreamableHTTPTransport",
    "ToolNamespaceCollisionError",
    "build_transports_from_config",
    "load_client_group",
    "load_mcp_servers_config",
)

_EXPORT_MODULE_MAP: "dict[str, str]" = {
    "BaseMCPClientTransport": "litestar_mcp.mcp.transports.base",
    "ClientGroup": "litestar_mcp.mcp.transports.group",
    "LegacySSEClientTransport": "litestar_mcp.mcp.transports.legacy_sse",
    "LitestarStoreOAuthTokenStorage": "litestar_mcp.mcp.transports.oauth",
    "MCPClientConfigPolicy": "litestar_mcp.mcp.transports.config_loader",
    "MCPClientServerConfig": "litestar_mcp.mcp.transports.config_loader",
    "MCPClientTransport": "litestar_mcp.mcp.transports.base",
    "MCPServersConfig": "litestar_mcp.mcp.transports.config_loader",
    "MemoryOAuthTokenStorage": "litestar_mcp.mcp.transports.oauth",
    "OAuthClientConfig": "litestar_mcp.mcp.transports.oauth",
    "OAuthClientError": "litestar_mcp.mcp.transports.oauth",
    "OAuthClientProvider": "litestar_mcp.mcp.transports.oauth",
    "OAuthTokenSet": "litestar_mcp.mcp.transports.oauth",
    "OAuthTokenStorage": "litestar_mcp.mcp.transports.oauth",
    "StdioClientTransport": "litestar_mcp.mcp.transports.stdio",
    "StdioServerCommandPolicy": "litestar_mcp.mcp.transports.stdio",
    "StreamableHTTPTransport": "litestar_mcp.mcp.transports.streamable_http",
    "ToolNamespaceCollisionError": "litestar_mcp.mcp.transports.group",
    "build_transports_from_config": "litestar_mcp.mcp.transports.config_loader",
    "load_client_group": "litestar_mcp.mcp.transports.config_loader",
    "load_mcp_servers_config": "litestar_mcp.mcp.transports.config_loader",
}


def __getattr__(name: "str") -> "Any":
    """Lazily resolve public MCP transport exports on first attribute access."""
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

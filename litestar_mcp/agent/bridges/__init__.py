"""Bidirectional protocol bridges for MCP, A2A, and ACP."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.agent.bridges.a2a import a2a_to_tools, agent_to_a2a
    from litestar_mcp.agent.bridges.acp import acp_to_a2a, acp_to_tools, agent_to_acp
    from litestar_mcp.agent.bridges.mcp import (
        agent_to_mcp,
        discover_mcp_tools,
        mcp_to_tools,
        workflow_to_mcp,
    )

__all__ = (
    "a2a_to_tools",
    "acp_to_a2a",
    "acp_to_tools",
    "agent_to_a2a",
    "agent_to_acp",
    "agent_to_mcp",
    "discover_mcp_tools",
    "mcp_to_tools",
    "workflow_to_mcp",
)

_MODULE_MAP: dict[str, str] = {
    "a2a_to_tools": "litestar_mcp.agent.bridges.a2a",
    "agent_to_a2a": "litestar_mcp.agent.bridges.a2a",
    "acp_to_a2a": "litestar_mcp.agent.bridges.acp",
    "acp_to_tools": "litestar_mcp.agent.bridges.acp",
    "agent_to_acp": "litestar_mcp.agent.bridges.acp",
    "agent_to_mcp": "litestar_mcp.agent.bridges.mcp",
    "discover_mcp_tools": "litestar_mcp.agent.bridges.mcp",
    "mcp_to_tools": "litestar_mcp.agent.bridges.mcp",
    "workflow_to_mcp": "litestar_mcp.agent.bridges.mcp",
}


def __getattr__(name: str) -> Any:
    """Lazily import bridge attributes on demand."""
    if mod_path := _MODULE_MAP.get(name):
        mod = importlib.import_module(mod_path)
        return getattr(mod, name)

    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """Return available module attributes including lazy exports."""
    return sorted({*globals().keys(), *__all__})

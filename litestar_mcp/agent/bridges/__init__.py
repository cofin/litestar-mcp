"""Bidirectional protocol bridges for MCP, A2A, and ACP."""

from typing import TYPE_CHECKING, Any

from litestar_mcp.agent.bridges.mcp import (
    agent_to_mcp,
    discover_mcp_tools,
    mcp_to_tools,
)

if TYPE_CHECKING:
    from litestar_mcp.agent.bridges.a2a import agent_to_a2a
    from litestar_mcp.agent.bridges.acp import acp_to_a2a, acp_to_tools, agent_to_acp

__all__ = (
    "acp_to_a2a",
    "acp_to_tools",
    "agent_to_a2a",
    "agent_to_acp",
    "agent_to_mcp",
    "discover_mcp_tools",
    "mcp_to_tools",
)

_ACP_EXPORTS: frozenset[str] = frozenset({"acp_to_a2a", "acp_to_tools", "agent_to_acp"})


def __getattr__(name: str) -> Any:
    if name == "agent_to_a2a":
        from litestar_mcp.agent.bridges.a2a import agent_to_a2a

        return agent_to_a2a
    if name in _ACP_EXPORTS:
        from litestar_mcp.agent.bridges import acp as acp_bridges

        return getattr(acp_bridges, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals().keys(), *__all__})

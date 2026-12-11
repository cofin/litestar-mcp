"""Snippet: framework-level Litestar registration with an exposed MCP tool."""

# --8<-- [start:example]
from litestar import Litestar, get

from litestar_mcp import LitestarMCP


@get("/notes", mcp_tool="list_notes")
async def list_notes() -> list[dict[str, str]]:
    """Return available notes."""
    return [{"id": "1", "title": "Project roadmap"}]


app = Litestar(route_handlers=[list_notes], plugins=[LitestarMCP()])
# --8<-- [end:example]


def build() -> Litestar:
    """Return the configured Litestar application for snippet smoke testing."""
    return app

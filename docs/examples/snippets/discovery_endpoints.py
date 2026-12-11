"""Snippet: Streamable HTTP session and origin settings for MCP discovery."""

# --8<-- [start:example]
from litestar import Litestar, get

from litestar_mcp import LitestarMCP, MCPConfig


@get("/status", mcp_tool="service_status")
async def service_status() -> dict[str, str]:
    """Return current service status."""
    return {"status": "ok"}


app = Litestar(
    route_handlers=[service_status],
    plugins=[
        LitestarMCP(
            MCPConfig(
                name="Status API",
                session_ttl_seconds=1800,
                enable_get_sse=True,
                allowed_origins=["https://app.example.com"],
            )
        )
    ],
)
# --8<-- [end:example]


def build() -> Litestar:
    """Return the configured Litestar application for snippet smoke testing."""
    return app

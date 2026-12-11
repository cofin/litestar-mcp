"""Snippet: Dual A2UI v1.0 and SEP-1865 MCP Apps surface registration."""

# --8<-- [start:example]
import msgspec
from litestar import Litestar, get

from litestar_mcp import LitestarMCP, mcp_tool
from litestar_mcp.mcp.ui import (
    Button,
    CallMcpToolAction,
    Card,
    Column,
    DataBinding,
    Table,
    TableColumn,
    Text,
    UISurface,
    register_dual_ui_surface,
)


class ServiceItem(msgspec.Struct):
    """Single service row rendered inside the dual UI table."""

    name: str
    status: str


class ServiceHealthReport(msgspec.Struct):
    """Typed tool output bound to the A2UI surface data model."""

    summary: str
    items: list[ServiceItem]


surface = UISurface(
    surface_id="service_health",
    title="Service Health",
    root=Card(
        id="health_card",
        title="Service Health",
        subtitle=DataBinding("/summary"),
        children=(
            Column(
                id="health_column",
                children=(
                    Text(id="health_summary", text=DataBinding("/summary"), variant="h2"),
                    Table(
                        id="health_table",
                        columns=(
                            TableColumn(key="name", label="Service"),
                            TableColumn(key="status", label="Status"),
                        ),
                        rows=DataBinding("/items"),
                    ),
                    Button(
                        id="refresh_button",
                        label="Refresh",
                        action=CallMcpToolAction(
                            name="service_health",
                            target_data_path="/",
                        ),
                    ),
                ),
            ),
        ),
    ),
    data_model={
        "summary": "All services operational",
        "items": [{"name": "api", "status": "healthy"}],
    },
)

mcp_plugin = LitestarMCP()
dual_ui_meta = register_dual_ui_surface(mcp_plugin, surface, include_data_model=True)


@mcp_tool(
    "service_health",
    output_schema=True,
    title="Service Health",
    description="Return current service health status for A2UI and SEP-1865 UI renderers.",
    meta=dual_ui_meta,
)
@get("/ui/service-health", sync_to_thread=False)
def service_health() -> ServiceHealthReport:
    """Return typed service health metrics matching the surface bindings."""
    return ServiceHealthReport(
        summary="All services operational",
        items=[ServiceItem(name="api", status="healthy")],
    )


app = Litestar(route_handlers=[service_health], plugins=[mcp_plugin])
# --8<-- [end:example]


def build() -> Litestar:
    """Return the configured Litestar application for snippet smoke testing."""
    return app

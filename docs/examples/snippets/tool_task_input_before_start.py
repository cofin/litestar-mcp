"""Task-capable tool that completes an MRTR input round before task creation."""

# --8<-- [start:example]
from litestar import post
from litestar.di import NamedDependency

from litestar_mcp import (
    MCPConfig,
    MCPInputRequiredResult,
    MCPRequestContext,
    MCPRequestStateConfig,
    confirm_tool_call,
    mcp_tool,
)

mcp_config = MCPConfig(tasks=True, tool_request_state=MCPRequestStateConfig())


@mcp_tool(
    task_support="required",
    task_input_before_start=True,
)
@post("/reports")
async def publish_report(
    mcp_context: NamedDependency[MCPRequestContext],
) -> MCPInputRequiredResult | dict[str, str]:
    if challenge := confirm_tool_call(
        "Publish this report?",
        confirmation_id="publish-report",
        context=mcp_context,
    ):
        return challenge
    return {"status": "published"}


# --8<-- [end:example]

"""Multi-round-trip result coverage for every supported MCP primitive."""

from typing import Any, cast

import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency
from litestar.testing import TestClient

from litestar_mcp import (
    LitestarMCP,
    MCPInputRequiredResult,
    MCPRequestContext,
    mcp_prompt,
    mcp_resource,
    mcp_tool,
)
from tests.unit.conftest import mcp_post


def _rpc(client: TestClient[Any], method: str, params: dict[str, Any]) -> dict[str, Any]:
    return cast("dict[str, Any]", mcp_post(client, method, params).json())


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("tools/call", {"name": "interactive_tool", "arguments": {}}),
        ("resources/read", {"uri": "litestar://interactive_resource"}),
        ("prompts/get", {"name": "interactive_prompt", "arguments": {}}),
    ],
)
def test_mrtr_input_required_and_retry(method: str, params: dict[str, Any]) -> None:
    def interactive(context: MCPRequestContext) -> MCPInputRequiredResult | dict[str, Any]:
        if context.input_responses is None:
            return MCPInputRequiredResult(
                input_requests={"confirm": {"type": "elicitation", "message": "Continue?"}},
                request_state="integrity-protected-state",
            )
        return {"messages": []} if method == "prompts/get" else {"accepted": context.input_responses["confirm"]}

    def interactive_tool(mcp_context: NamedDependency[MCPRequestContext]) -> MCPInputRequiredResult | dict[str, Any]:
        return interactive(mcp_context)

    def interactive_resource(
        mcp_context: NamedDependency[MCPRequestContext],
    ) -> MCPInputRequiredResult | dict[str, Any]:
        return interactive(mcp_context)

    tool = mcp_tool(name="interactive_tool")(get("/tool", sync_to_thread=False)(interactive_tool))
    resource = mcp_resource(name="interactive_resource")(get("/resource", sync_to_thread=False)(interactive_resource))

    @mcp_prompt(name="interactive_prompt")
    def prompt(context: MCPRequestContext) -> MCPInputRequiredResult | dict[str, Any]:
        return interactive(context)

    app = Litestar(route_handlers=[tool, resource], plugins=[LitestarMCP(prompts=[prompt])])
    with TestClient(app=app) as client:
        first = _rpc(client, method, params)["result"]
        retry_params = {
            **params,
            "inputResponses": {"confirm": True},
            "requestState": first["requestState"],
        }
        second = _rpc(client, method, retry_params)["result"]

    assert first["resultType"] == "input_required"
    assert first["requestState"] == "integrity-protected-state"
    assert second["resultType"] == "complete"

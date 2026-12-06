"""Regression coverage for server-owned MCP tool continuations."""

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from litestar import Litestar, post
from litestar.enums import ScopeType
from litestar.middleware import ASGIMiddleware
from litestar.testing import AsyncTestClient, TestClient

from litestar_mcp import (
    LitestarMCP,
    MCPConfig,
    MCPInputRequiredResult,
    MCPRequestStateConfig,
    MCPTaskConfig,
    confirm_tool_call,
    get_mcp_request_context,
    mcp_tool,
)
from litestar_mcp.core.jsonrpc import INVALID_PARAMS
from litestar_mcp.mcp import request_state
from litestar_mcp.mcp.service import TASKS_EXTENSION
from tests.unit.conftest import mcp_post, mcp_post_async

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Receive, Scope, Send


class _TrustedOwnerMiddleware(ASGIMiddleware):
    """Seed a trusted identity for this dedicated test app."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        cast("dict[str, Any]", scope)["litestar_mcp.owner_id"] = "test-owner"
        await next_app(scope, receive, send)


def test_state_only_round_trip() -> None:
    @post("/resume", mcp_tool="resume")
    async def resume() -> "MCPInputRequiredResult | dict[str, str]":
        state = get_mcp_request_context().request_state
        if state is None:
            return MCPInputRequiredResult(request_state="internal-value")
        return {"state": state}

    app = Litestar(
        route_handlers=[resume],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    with TestClient(app) as client:
        params = {"name": "resume"}
        response = mcp_post(client, "tools/call", params)
        assert response.status_code == 200, response.text
        challenge = response.json()["result"]
        handle = challenge["requestState"]
        assert challenge["resultType"] == "input_required"
        assert handle != "internal-value"
        continuation = {**params, "requestState": handle}
        result = mcp_post(client, "tools/call", continuation, msg_id=2).json()["result"]
        assert result["structuredContent"] == {"state": "internal-value"}
        assert mcp_post(client, "tools/call", continuation, msg_id=3).json()["error"]["code"] == INVALID_PARAMS


def test_expired_handle_is_rejected_and_releases_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    @post("/resume", mcp_tool="resume")
    async def resume() -> MCPInputRequiredResult:
        return MCPInputRequiredResult(request_state="pending")

    app = Litestar(
        route_handlers=[resume],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig(ttl_seconds=1, max_pending=1)))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    with TestClient(app) as client:
        params = {"name": "resume"}
        challenge = mcp_post(client, "tools/call", params).json()["result"]
        expired_at = time.time() + 2
        monkeypatch.setattr(request_state, "time", SimpleNamespace(time=lambda: expired_at))
        continuation = {**params, "requestState": challenge["requestState"]}
        assert mcp_post(client, "tools/call", continuation, msg_id=2).json()["error"]["code"] == INVALID_PARAMS
        monkeypatch.undo()
        fresh = mcp_post(client, "tools/call", params, msg_id=3).json()["result"]
        assert fresh["requestState"] != challenge["requestState"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "confirm_value", "expected"),
    [("accept", True, 1), ("accept", False, 0), ("accept", "true", 0), ("decline", True, 0), ("cancel", True, 0)],
)
async def test_confirmation_has_at_most_one_accepted_call(
    decision: str, confirm_value: bool | str, expected: int
) -> None:
    completed = 0

    @post("/confirm", mcp_tool="confirm")
    async def confirm() -> "MCPInputRequiredResult | dict[str, bool]":
        nonlocal completed
        if challenge := confirm_tool_call("Proceed with the example?", confirmation_id="example"):
            return challenge
        completed += 1
        return {"complete": True}

    app = Litestar(
        route_handlers=[confirm],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    async with AsyncTestClient(app) as client:
        params = {
            "name": "confirm",
            "_meta": {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}},
        }
        response = await mcp_post_async(client, "tools/call", params)
        challenge = response.json()["result"]
        continuation = {
            **params,
            "requestState": challenge["requestState"],
            "inputResponses": {"confirmation": {"action": decision, "content": {"confirm": confirm_value}}},
        }
        responses = await asyncio.gather(
            mcp_post_async(client, "tools/call", continuation, msg_id=2),
            mcp_post_async(client, "tools/call", continuation, msg_id=3),
        )
        assert completed == expected
        assert sum("result" in response.json() for response in responses) == completed


def test_state_only_continuation_admits_a_pre_start_task() -> None:
    @mcp_tool(name="prepare", task_support="required", task_input_before_start=True)
    @post("/prepare")
    async def prepare() -> "MCPInputRequiredResult | dict[str, str]":
        state = get_mcp_request_context().request_state
        return MCPInputRequiredResult(request_state="prepared") if state is None else {"state": state}

    app = Litestar(
        route_handlers=[prepare],
        plugins=[
            LitestarMCP(
                MCPConfig(tasks=MCPTaskConfig(executor="in_process"), tool_request_state=MCPRequestStateConfig())
            )
        ],
        middleware=[_TrustedOwnerMiddleware()],
    )
    params = {
        "name": "prepare",
        "_meta": {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
    }
    with TestClient(app) as client:
        challenge = mcp_post(client, "tools/call", params).json()["result"]
        continuation = {**params, "requestState": challenge["requestState"]}
        assert mcp_post(client, "tools/call", continuation, msg_id=2).json()["result"]["resultType"] == "task"
        assert mcp_post(client, "tools/call", continuation, msg_id=3).json()["error"]["code"] == INVALID_PARAMS


def test_confirmation_is_scoped_to_the_issued_action() -> None:
    action = "draft"

    @post("/confirm", mcp_tool="confirm")
    async def confirm() -> "MCPInputRequiredResult | dict[str, str]":
        return confirm_tool_call("Confirm this action?", confirmation_id=action) or {"action": action}

    app = Litestar(
        route_handlers=[confirm],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    params = {"name": "confirm", "_meta": {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}}
    with TestClient(app) as client:
        challenge = mcp_post(client, "tools/call", params).json()["result"]
        action = "publish"
        continuation = {
            **params,
            "requestState": challenge["requestState"],
            "inputResponses": {"confirmation": {"action": "accept", "content": {"confirm": True}}},
        }
        assert mcp_post(client, "tools/call", continuation, msg_id=2).json()["error"]["code"] == INVALID_PARAMS


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_confirmation_is_cleared_on_a_new_task_attempt(queued: bool) -> None:
    completed_attempts = 0

    @mcp_tool(name="prepare", task_support="required", task_input_before_start=True)
    @post("/prepare")
    async def prepare() -> "MCPInputRequiredResult | dict[str, bool]":
        nonlocal completed_attempts
        if challenge := confirm_tool_call("Publish the example?", confirmation_id="publish"):
            return challenge
        completed_attempts += 1
        return MCPInputRequiredResult(input_requests={"next": {"method": "roots/list"}}, request_state="after-publish")

    plugins: list[Any] = []
    if queued:
        queues = pytest.importorskip("litestar_queues")
        from litestar_mcp.queues import QueueTaskExecutor

        plugins.append(
            queues.QueuePlugin(
                queues.QueueConfig(
                    queue_backend="memory",
                    execution_backend="immediate",
                    worker=queues.WorkerConfig(placement="external"),
                )
            )
        )
        task_config = MCPTaskConfig(executor=QueueTaskExecutor())
    else:
        task_config = MCPTaskConfig(executor="in_process")
    plugins.append(LitestarMCP(MCPConfig(tasks=task_config, tool_request_state=MCPRequestStateConfig())))
    app = Litestar(route_handlers=[prepare], plugins=plugins, middleware=[_TrustedOwnerMiddleware()])
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}, "elicitation": {}},
    }

    async with AsyncTestClient(app) as client:
        call = {"name": "prepare", "_meta": meta}
        initial = (await mcp_post_async(client, "tools/call", call)).json()["result"]
        continued = await mcp_post_async(
            client,
            "tools/call",
            {
                **call,
                "requestState": initial["requestState"],
                "inputResponses": {"confirmation": {"action": "accept", "content": {"confirm": True}}},
            },
            msg_id=2,
        )
        task = {"taskId": continued.json()["result"]["taskId"], "_meta": meta}

        async def wait_for_status(status: str) -> None:
            while (await mcp_post_async(client, "tasks/get", task)).json()["result"]["status"] != status:  # noqa: ASYNC110
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_status("input_required"), timeout=2)
        assert completed_attempts == 1
        await mcp_post_async(client, "tasks/update", {**task, "inputResponses": {"next": {"roots": []}}})
        await asyncio.wait_for(wait_for_status("completed"), timeout=2)
        assert completed_attempts == 1

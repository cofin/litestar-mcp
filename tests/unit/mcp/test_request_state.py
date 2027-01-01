"""Regression coverage for server-owned MCP tool continuations."""

import asyncio
import functools
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any, cast

import anyio
import msgspec
import pytest
from litestar import Litestar, Request, Response, post
from litestar.di import NamedDependency
from litestar.enums import ScopeType
from litestar.middleware import ASGIMiddleware
from litestar.params import FromQuery
from litestar.testing import AsyncTestClient, RequestFactory, TestClient

from litestar_mcp import (
    LitestarMCP,
    MCPConfig,
    MCPInputRequiredResult,
    MCPRequestContext,
    MCPRequestStateConfig,
    MCPStdioContext,
    MCPTaskConfig,
    RedisRequestStateStore,
    RequestStateRecord,
    confirm_tool_call,
    mcp_tool,
    tool,
)
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp import request_state
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.elicitation import Elicit, ElicitationResponse, Resolve
from litestar_mcp.mcp.service import MISSING_REQUIRED_CLIENT_CAPABILITY, TASKS_EXTENSION, MCPHandlerService
from litestar_mcp.mcp.stdio import run_stdio_async
from tests.unit.conftest import mcp_post, mcp_post_async

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Receive, Scope, Send


class _TrustedOwnerMiddleware(ASGIMiddleware):
    """Seed a trusted identity for this dedicated test app."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        cast("dict[str, Any]", scope).setdefault("state", {})["litestar_mcp.owner_id"] = "test-owner"
        await next_app(scope, receive, send)


def test_state_only_round_trip() -> None:
    @post("/resume", mcp_tool="resume")
    async def resume(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, str]":
        state = mcp_context.request_state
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
    async def confirm(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, bool]":
        nonlocal completed
        if challenge := confirm_tool_call("Proceed with the example?", confirmation_id="example", context=mcp_context):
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
    async def prepare(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, str]":
        state = mcp_context.request_state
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
    async def confirm(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, str]":
        return confirm_tool_call("Confirm this action?", confirmation_id=action, context=mcp_context) or {
            "action": action
        }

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
    async def prepare(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, bool]":
        nonlocal completed_attempts
        if challenge := confirm_tool_call("Publish the example?", confirmation_id="publish", context=mcp_context):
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


class _HeaderOwnerMiddleware(ASGIMiddleware):
    """Seed a trusted owner from a dedicated test header when present."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", ())}
        if owner := headers.get(b"x-test-owner"):
            cast("dict[str, Any]", scope).setdefault("state", {})["litestar_mcp.owner_id"] = owner
        await next_app(scope, receive, send)


def test_confirm_tool_call_on_registered_tool_and_catchall_exception_handler() -> None:
    completed = 0

    @tool("remove_item", description="Remove an item after confirmation")
    async def remove_item(
        item_id: str,
        mcp_context: MCPRequestContext,
    ) -> "MCPInputRequiredResult | dict[str, str]":
        nonlocal completed
        if challenge := confirm_tool_call(f"Remove {item_id}?", confirmation_id="remove-item", context=mcp_context):
            return challenge
        completed += 1
        return {"removed": item_id}

    def catch_all(_request: "Request[Any, Any, Any]", _exc: Exception) -> Response[dict[str, str]]:
        return Response({"error": "swallowed"}, status_code=500)

    plugin = LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))
    plugin.register_tool(remove_item)
    app = Litestar(
        plugins=[plugin],
        middleware=[_TrustedOwnerMiddleware()],
        exception_handlers={Exception: catch_all},
    )
    with TestClient(app) as client:
        missing_cap = mcp_post(client, "tools/call", {"name": "remove_item", "arguments": {"item_id": "42"}})
        assert missing_cap.status_code == 400
        err = missing_cap.json()["error"]
        assert err["code"] == MISSING_REQUIRED_CLIENT_CAPABILITY
        assert err["data"] == {"requiredCapabilities": {"elicitation": {"form": {}}}}

        params = {
            "name": "remove_item",
            "arguments": {"item_id": "42"},
            "_meta": {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}},
        }
        first = mcp_post(client, "tools/call", params, msg_id=2)
        assert first.status_code == 200
        challenge = first.json()["result"]
        assert challenge["resultType"] == "input_required"
        assert "confirmation_id" not in challenge
        assert completed == 0

        second = mcp_post(
            client,
            "tools/call",
            {
                **params,
                "requestState": challenge["requestState"],
                "inputResponses": {"confirmation": {"action": "accept", "content": {"confirm": True}}},
            },
            msg_id=3,
        )
        assert second.status_code == 200
        assert second.json()["result"]["structuredContent"] == {"removed": "42"}
        assert completed == 1


@pytest.mark.asyncio
async def test_confirmation_mismatch_on_pre_start_task_rejects_with_invalid_params() -> None:
    action = "draft"
    ran = 0

    @mcp_tool(name="publish_task", task_support="required", task_input_before_start=True)
    @post("/publish-task")
    async def publish_task(
        mcp_context: NamedDependency[MCPRequestContext],
    ) -> "MCPInputRequiredResult | dict[str, str]":
        nonlocal ran
        if challenge := confirm_tool_call("Proceed?", confirmation_id=action, context=mcp_context):
            return challenge
        ran += 1
        return {"action": action}

    app = Litestar(
        route_handlers=[publish_task],
        plugins=[
            LitestarMCP(
                MCPConfig(tasks=MCPTaskConfig(executor="in_process"), tool_request_state=MCPRequestStateConfig())
            )
        ],
        middleware=[_TrustedOwnerMiddleware()],
    )
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}, "elicitation": {}}
    }
    async with AsyncTestClient(app) as client:
        call = {"name": "publish_task", "_meta": meta}
        initial = (await mcp_post_async(client, "tools/call", call)).json()["result"]
        action = "publish"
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
        task_id = continued.json()["result"]["taskId"]
        task = {"taskId": task_id, "_meta": meta}

        async def wait_terminal() -> dict[str, Any]:
            while True:
                status_payload = cast(
                    "dict[str, Any]", (await mcp_post_async(client, "tasks/get", task)).json()["result"]
                )
                if status_payload["status"] in {"completed", "failed", "cancelled"}:
                    return status_payload
                await asyncio.sleep(0.01)

        terminal = await asyncio.wait_for(wait_terminal(), timeout=2)
        assert terminal["status"] == "failed"
        assert ran == 0
        assert terminal["error"]["code"] == INVALID_PARAMS


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ttl_seconds": 0},
        {"ttl_seconds": -5},
        {"ttl_seconds": True},
        {"max_pending": 0},
        {"max_pending": False},
        {"secret": b"too-short"},
        {"store": cast("Any", object()), "namespace": "app"},
        {"store": cast("Any", object()), "secret": b"x" * 32, "namespace": "   "},
    ],
)
def test_request_state_config_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        MCPRequestStateConfig(**kwargs)


def test_request_state_binding_isolation_canonical_digest_and_capacity() -> None:
    ran = 0

    @tool("first", description="First tool")
    async def first(
        mcp_context: MCPRequestContext,
        payload: dict[str, Any] | None = None,
    ) -> "MCPInputRequiredResult | dict[str, Any]":
        nonlocal ran
        state = mcp_context.request_state
        if state is None:
            return MCPInputRequiredResult(request_state="round-1")
        ran += 1
        return {"state": state, "payload": payload}

    @tool("other", description="Other tool")
    async def other(payload: dict[str, Any] | None = None) -> "MCPInputRequiredResult | dict[str, Any]":
        nonlocal ran
        ran += 1
        return {"payload": payload}

    plugin = LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig(max_pending=1)))
    plugin.register_tool(first)
    plugin.register_tool(other)
    app = Litestar(
        plugins=[plugin],
        middleware=[_HeaderOwnerMiddleware()],
    )
    with TestClient(app) as client:
        anon = mcp_post(client, "tools/call", {"name": "first", "arguments": {"payload": {"a": 1, "b": [1, 2]}}})
        assert anon.json()["error"]["code"] == INVALID_PARAMS

        owner_a = {"X-Test-Owner": "alice"}
        owner_b = {"X-Test-Owner": "bob"}
        args = {"payload": {"b": [1, 2], "a": 1, "n": None}}
        issued = mcp_post(client, "tools/call", {"name": "first", "arguments": args}, headers=owner_a).json()["result"]
        handle = issued["requestState"]

        over_cap = mcp_post(client, "tools/call", {"name": "first", "arguments": args}, headers=owner_a, msg_id=2)
        assert over_cap.json()["error"]["code"] == INTERNAL_ERROR

        for headers, params in (
            (owner_b, {"name": "first", "arguments": args, "requestState": handle}),
            (owner_a, {"name": "other", "arguments": args, "requestState": handle}),
            (
                owner_a,
                {"name": "first", "arguments": {"payload": {"b": [2, 1], "a": 1, "n": None}}, "requestState": handle},
            ),
            (owner_a, {"name": "first", "arguments": {"payload": {"b": [1, 2], "a": 1}}, "requestState": handle}),
            (
                owner_a,
                {"name": "first", "arguments": args, "requestState": handle[:-1] + ("0" if handle[-1] != "0" else "1")},
            ),
            (owner_a, {"name": "first", "arguments": args, "requestState": "forged"}),
            (owner_a, {"name": "first", "arguments": args, "requestState": handle, "inputResponses": None}),
        ):
            rejected = mcp_post(client, "tools/call", params, headers=headers, msg_id=3)
            assert rejected.json()["error"]["code"] == INVALID_PARAMS
        assert ran == 0

        reordered_args = {"payload": {"n": None, "a": 1, "b": [1, 2]}}
        accepted = mcp_post(
            client,
            "tools/call",
            {"name": "first", "arguments": reordered_args, "requestState": handle},
            headers=owner_a,
            msg_id=4,
        )
        assert accepted.json()["result"]["structuredContent"] == {
            "state": "round-1",
            "payload": reordered_args["payload"],
        }
        assert ran == 1


def test_request_state_custom_owner_key_isolates_overlapping_subjects() -> None:
    @post("/tenant-op", mcp_tool="tenant_op")
    async def tenant_op(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, str]":
        state = mcp_context.request_state
        return MCPInputRequiredResult(request_state="ok") if state is None else {"state": state}

    def tenant_owner(ctx: Any) -> str | None:
        tenant = ctx.request.headers.get("x-tenant") if ctx.request is not None else None
        return f"{tenant}:{ctx.owner_id}" if tenant and ctx.owner_id else None

    app = Litestar(
        route_handlers=[tenant_op],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig(owner_key=tenant_owner)))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    with TestClient(app) as client:
        issued = mcp_post(client, "tools/call", {"name": "tenant_op"}, headers={"X-Tenant": "t1"}).json()["result"]
        handle = issued["requestState"]
        wrong_tenant = mcp_post(
            client,
            "tools/call",
            {"name": "tenant_op", "requestState": handle},
            headers={"X-Tenant": "t2"},
            msg_id=2,
        )
        assert wrong_tenant.json()["error"]["code"] == INVALID_PARAMS
        same_tenant = mcp_post(
            client,
            "tools/call",
            {"name": "tenant_op", "requestState": handle},
            headers={"X-Tenant": "t1"},
            msg_id=3,
        )
        assert same_tenant.json()["result"]["structuredContent"] == {"state": "ok"}


def test_request_state_partial_input_responses_and_envelope_validation() -> None:
    @post("/multi", mcp_tool="multi")
    async def multi(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, Any]":
        if mcp_context.request_state is None:
            return MCPInputRequiredResult(
                request_state="step-1",
                input_requests={
                    "root": {"method": "roots/list"},
                    "sample": {"method": "sampling/createMessage"},
                },
            )
        return {"state": mcp_context.request_state, "responses": mcp_context.input_responses}

    app = Litestar(
        route_handlers=[multi],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    with TestClient(app) as client:
        first = mcp_post(client, "tools/call", {"name": "multi"}).json()["result"]
        partial = mcp_post(
            client,
            "tools/call",
            {
                "name": "multi",
                "requestState": first["requestState"],
                "inputResponses": {
                    "root": {"roots": [{"uri": "file:///tmp/demo", "name": "demo"}]},
                    "extra": {"ignored": True},
                },
            },
            msg_id=2,
        ).json()["result"]
        assert partial["resultType"] == "input_required"
        assert set(partial["inputRequests"]) == {"sample"}

        bad_sampling = mcp_post(
            client,
            "tools/call",
            {
                "name": "multi",
                "requestState": partial["requestState"],
                "inputResponses": {"sample": {"role": "assistant", "model": "m", "content": []}},
            },
            msg_id=3,
        )
        assert bad_sampling.json()["error"]["code"] == INVALID_PARAMS

        fresh = mcp_post(client, "tools/call", {"name": "multi"}, msg_id=4).json()["result"]
        done = mcp_post(
            client,
            "tools/call",
            {
                "name": "multi",
                "requestState": fresh["requestState"],
                "inputResponses": {
                    "root": {"roots": [{"uri": "file:///tmp/demo"}]},
                    "sample": {"role": "assistant", "model": "m", "content": {"type": "text", "text": "ok"}},
                    "extra": {"ignored": True},
                },
            },
            msg_id=5,
        ).json()["result"]
        assert done["structuredContent"]["state"] == "step-1"
        assert set(done["structuredContent"]["responses"]) == {"root", "sample"}


def test_confirm_tool_call_error_paths() -> None:
    empty_ctx = MCPRequestContext(client_id="unit", owner_id="test-owner")
    with pytest.raises(ValueError, match="confirmation_id"):
        confirm_tool_call("Proceed?", confirmation_id="   ", context=empty_ctx)
    with pytest.raises(RuntimeError):
        confirm_tool_call("Proceed?", confirmation_id="outside", context=RequestFactory().get("/"))

    @post("/unprotected", mcp_tool="unprotected")
    async def unprotected(
        mcp_context: NamedDependency[MCPRequestContext],
    ) -> "MCPInputRequiredResult | dict[str, bool]":
        if challenge := confirm_tool_call("Proceed?", confirmation_id="action", context=mcp_context):
            return challenge
        return {"ok": True}

    app = Litestar(route_handlers=[unprotected], plugins=[LitestarMCP()], middleware=[_TrustedOwnerMiddleware()])
    with TestClient(app) as client:
        res = mcp_post(client, "tools/call", {"name": "unprotected"}).json()["result"]
        assert res["isError"] is True


@pytest.mark.asyncio
async def test_redis_request_state_store_adapter() -> None:
    class _FakeRedis:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}

        async def set(self, name: str, value: bytes, *, ex: int, nx: bool) -> bool:
            assert ex > 0
            if nx and name in self.data:
                return False
            self.data[name] = value
            return True

        async def getdel(self, name: str) -> bytes | None:
            return self.data.pop(name, None)

    store = RedisRequestStateStore(_FakeRedis())
    record = RequestStateRecord(expires_at=time.time() + 60, state="ok", requests={})
    await store.issue("k1", record, 60)
    with pytest.raises(RuntimeError, match="Cannot allocate request state"):
        await store.issue("k1", record, 60)
    assert await store.consume("k1") == record
    assert await store.consume("k1") is None

    expired = RequestStateRecord(expires_at=time.time() - 5, state="old", requests={})
    await store.issue("k2", expired, 1)
    assert await store.consume("k2") is None


@pytest.mark.anyio
async def test_request_state_over_stdio_transport() -> None:
    @tool("confirm_stdio", description="State-only tool over stdio")
    async def confirm_stdio(mcp_context: MCPRequestContext) -> "MCPInputRequiredResult | dict[str, str]":
        state = mcp_context.request_state
        if state is None:
            return MCPInputRequiredResult(request_state="stdio-secret")
        return {"state": state}

    plugin = LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))
    plugin.register_tool(confirm_stdio)
    app = Litestar(plugins=[plugin])

    in_send, in_recv = anyio.create_memory_object_stream[bytes](16)
    out_send, out_recv = anyio.create_memory_object_stream[bytes](16)

    class _StreamReader:
        async def receive(self, max_bytes: int = 65536) -> bytes:
            return await in_recv.receive()

        async def aclose(self) -> None:
            await in_recv.aclose()

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: object) -> None:
            await self.aclose()

    class _StreamWriter:
        async def send(self, item: bytes) -> None:
            await out_send.send(item)

        async def send_eof(self) -> None:
            await out_send.aclose()

        async def aclose(self) -> None:
            await out_send.aclose()

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: object) -> None:
            await self.aclose()

    async def read_msg() -> dict[str, Any]:
        buf = b""
        while b"\n" not in buf:
            buf += await out_recv.receive()
        return cast("dict[str, Any]", decode_json(buf.split(b"\n", 1)[0]))

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            functools.partial(
                run_stdio_async,
                app,
                stdio_context=MCPStdioContext(owner_id="local-user"),
                stdin=cast("Any", _StreamReader()),
                stdout=cast("Any", _StreamWriter()),
            )
        )
        await in_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "c", "version": "1"},
                    },
                }
            )
            + b"\n"
        )
        _ = await read_msg()
        await in_send.send(
            encode_json({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "confirm_stdio"}})
            + b"\n"
        )
        first = (await read_msg())["result"]
        assert first["resultType"] == "input_required"
        await in_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "confirm_stdio", "requestState": first["requestState"]},
                }
            )
            + b"\n"
        )
        second = (await read_msg())["result"]
        assert second["structuredContent"] == {"state": "stdio-secret"}
        await in_send.aclose()


def test_request_state_manager_isolated_per_config_and_updated_on_change() -> None:
    app = Litestar()
    cfg_a = MCPConfig(tool_request_state=MCPRequestStateConfig())
    cfg_b = MCPConfig(tool_request_state=MCPRequestStateConfig())

    svc_a1 = MCPHandlerService(cfg_a, {}, {}, {}, app, None)
    svc_a2 = MCPHandlerService(cfg_a, {}, {}, {}, app, None)
    svc_b = MCPHandlerService(cfg_b, {}, {}, {}, app, None)

    assert svc_a1.request_state is not None
    assert svc_a1.request_state is svc_a2.request_state
    assert svc_b.request_state is not None
    assert svc_a1.request_state is not svc_b.request_state

    cfg_a.tool_request_state = MCPRequestStateConfig(ttl_seconds=60)
    svc_a3 = MCPHandlerService(cfg_a, {}, {}, {}, app, None)
    svc_a4 = MCPHandlerService(cfg_a, {}, {}, {}, app, None)
    assert svc_a3.request_state is not svc_a1.request_state
    assert svc_a3.request_state is svc_a4.request_state


@pytest.mark.parametrize(
    ("first_args", "second_args", "should_match"),
    [
        ({"amount": 10.0}, {"amount": 10}, True),
        ({"amount": -0.0}, {"amount": 0}, True),
        ({"nested": [{"v": 2.0}]}, {"nested": [{"v": 2}]}, True),
        ({"flag": True}, {"flag": 1}, False),
        ({"flag": False}, {"flag": 0}, False),
        ({"amount": 10.5}, {"amount": 10}, False),
    ],
)
def test_request_state_bind_normalizes_json_numbers(
    first_args: dict[str, Any],
    second_args: dict[str, Any],
    should_match: bool,
) -> None:
    manager = request_state.RequestStateManager(MCPRequestStateConfig())
    ctx = SimpleNamespace(owner_id="alice")
    binding_a = manager.bind(cast("Any", ctx), "pay", first_args)
    binding_b = manager.bind(cast("Any", ctx), "pay", second_args)
    assert binding_a is not None
    assert binding_b is not None
    assert (binding_a == binding_b) is should_match


@pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
def test_request_state_bind_rejects_non_finite_floats(bad_float: float) -> None:
    manager = request_state.RequestStateManager(MCPRequestStateConfig())
    ctx = SimpleNamespace(owner_id="alice")
    assert manager.bind(cast("Any", ctx), "pay", {"amount": bad_float}) is None


class _DeployApproval(msgspec.Struct):
    """Structured deployment approval payload for declarative form elicitation."""

    approved: bool
    """Whether deployment is approved."""
    reason: str = ""
    """Optional approval rationale."""


class _OwnerHeaderMiddleware(ASGIMiddleware):
    """Set `litestar_mcp.owner_id` from `X-Owner` header for request-state binding tests."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        headers = {k.decode("latin1").lower(): v.decode("utf-8") for k, v in scope.get("headers", ())}
        owner = headers.get("x-owner")
        if owner:
            cast("dict[str, Any]", scope).setdefault("state", {})["litestar_mcp.owner_id"] = owner
        await next_app(scope, receive, send)


def test_declarative_form_elicit_request_state_binding_replay_tamper_and_capability() -> None:
    """Verify declarative form Elicit enforces capabilities, single-use handles, and tamper checks."""
    calls = 0

    @post("/deploy-form", mcp_tool="deploy_form")
    async def deploy_form(
        env: FromQuery[str],
        approval: Annotated[_DeployApproval, Elicit("Approve deployment?")],
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"env": env, "approved": approval.approved, "reason": approval.reason}

    app = Litestar(
        route_handlers=[deploy_form],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_OwnerHeaderMiddleware()],
    )
    alice_headers = {"X-Owner": "alice"}
    bob_headers = {"X-Owner": "bob"}
    form_caps: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}

    with TestClient(app) as client:
        missing_cap = mcp_post(
            client,
            "tools/call",
            {"name": "deploy_form", "arguments": {"env": "prod"}},
            headers=alice_headers,
        )
        assert missing_cap.status_code == 400
        assert missing_cap.json()["error"]["code"] == MISSING_REQUIRED_CLIENT_CAPABILITY
        assert missing_cap.json()["error"]["data"] == {"requiredCapabilities": {"elicitation": {"form": {}}}}

        spoofed = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "prod", "approval": {"approved": True}},
                "_meta": form_caps,
            },
            headers=alice_headers,
            msg_id=2,
        )
        assert spoofed.json()["result"]["isError"] is True
        assert calls == 0

        challenge_resp = mcp_post(
            client,
            "tools/call",
            {"name": "deploy_form", "arguments": {"env": "prod"}, "_meta": form_caps},
            headers=alice_headers,
            msg_id=3,
        )
        assert challenge_resp.status_code == 200
        challenge = challenge_resp.json()["result"]
        assert challenge["resultType"] == "input_required"
        assert "approval" in challenge["inputRequests"]
        handle = challenge["requestState"]

        wrong_owner = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "prod"},
                "requestState": handle,
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True}}},
                "_meta": form_caps,
            },
            headers=bob_headers,
            msg_id=4,
        )
        assert wrong_owner.json()["error"]["code"] == INVALID_PARAMS

        wrong_args = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "staging"},
                "requestState": handle,
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True}}},
                "_meta": form_caps,
            },
            headers=alice_headers,
            msg_id=5,
        )
        assert wrong_args.json()["error"]["code"] == INVALID_PARAMS

        tampered = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "prod"},
                "requestState": handle[:-1] + ("0" if handle[-1] != "0" else "1"),
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True}}},
                "_meta": form_caps,
            },
            headers=alice_headers,
            msg_id=6,
        )
        assert tampered.json()["error"]["code"] == INVALID_PARAMS
        assert calls == 0

        accepted = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "prod"},
                "requestState": handle,
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True, "reason": "ship"}}},
                "_meta": form_caps,
            },
            headers=alice_headers,
            msg_id=7,
        )
        assert accepted.status_code == 200
        assert accepted.json()["result"]["structuredContent"] == {"env": "prod", "approved": True, "reason": "ship"}
        assert calls == 1

        replayed = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_form",
                "arguments": {"env": "prod"},
                "requestState": handle,
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True, "reason": "ship"}}},
                "_meta": form_caps,
            },
            headers=alice_headers,
            msg_id=8,
        )
        assert replayed.json()["error"]["code"] == INVALID_PARAMS
        assert calls == 1


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_declarative_elicit_decline_and_cancel_returns_tool_error(action: str) -> None:
    """Verify declined or cancelled non-nullable Elicit parameters return an isError tool result."""

    @post("/deploy-decline", mcp_tool="deploy_decline")
    async def deploy_decline(
        approval: Annotated[_DeployApproval, Elicit("Approve?")],
    ) -> dict[str, bool]:
        return {"approved": approval.approved}

    app = Litestar(
        route_handlers=[deploy_decline],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    meta: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
    with TestClient(app) as client:
        challenge = mcp_post(client, "tools/call", {"name": "deploy_decline", "_meta": meta}).json()["result"]
        declined = mcp_post(
            client,
            "tools/call",
            {
                "name": "deploy_decline",
                "requestState": challenge["requestState"],
                "inputResponses": {"approval": {"action": action}},
                "_meta": meta,
            },
            msg_id=2,
        ).json()["result"]
        assert declined["isError"] is True
        payload = decode_json(declined["content"][0]["text"])
        assert payload["action"] == action
        assert payload["parameter"] == "approval"


def test_declarative_url_elicit_and_resolve_with_request_state() -> None:
    """Verify URL-mode Elicit and custom Resolve work end-to-end with RequestStateConfig."""

    async def resolve_token(request_state: str | None = None, input_responses: dict[str, Any] | None = None) -> Any:
        if request_state is None:
            return MCPInputRequiredResult(
                input_requests={
                    "oauth_step": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "Enter code",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"code": {"type": "string"}},
                                "required": ["code"],
                            },
                        },
                    }
                },
                request_state="resolver-round-1",
            )
        code = (input_responses or {}).get("oauth_step", {}).get("content", {}).get("code")
        return f"{request_state}:{code}"

    @post("/connect", mcp_tool="connect_service")
    async def connect_service(
        auth: Annotated[ElicitationResponse, Elicit("Authorize app", mode="url", url="https://auth.example.com/start")],
        token: Annotated[str, Resolve(resolve_token)],
    ) -> dict[str, Any]:
        return {"accepted": auth.accepted, "token": token}

    app = Litestar(
        route_handlers=[connect_service],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    form_only: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
    both_caps: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}, "url": {}}}}

    with TestClient(app) as client:
        missing_url = mcp_post(client, "tools/call", {"name": "connect_service", "_meta": form_only})
        assert missing_url.status_code == 400
        assert missing_url.json()["error"]["code"] == MISSING_REQUIRED_CLIENT_CAPABILITY
        assert missing_url.json()["error"]["data"] == {"requiredCapabilities": {"elicitation": {"url": {}}}}

        first = mcp_post(client, "tools/call", {"name": "connect_service", "_meta": both_caps}, msg_id=2).json()[
            "result"
        ]
        assert first["resultType"] == "input_required"
        assert first["inputRequests"]["auth"]["params"]["mode"] == "url"
        assert first["inputRequests"]["auth"]["params"]["url"] == "https://auth.example.com/start"
        assert "oauth_step" in first["inputRequests"]

        completed = mcp_post(
            client,
            "tools/call",
            {
                "name": "connect_service",
                "requestState": first["requestState"],
                "inputResponses": {
                    "auth": {"action": "accept"},
                    "oauth_step": {"action": "accept", "content": {"code": "xyz"}},
                },
                "_meta": both_caps,
            },
            msg_id=3,
        ).json()["result"]
        assert completed["structuredContent"] == {"accepted": True, "token": "resolver-round-1:xyz"}


def test_declarative_elicit_coexists_with_confirm_tool_call_across_rounds() -> None:
    """Verify declarative Elicit followed by imperative confirm_tool_call preserves confirmation integrity."""
    executed = 0

    @post("/deploy-confirmed", mcp_tool="deploy_confirmed")
    async def deploy_confirmed(
        env: FromQuery[str],
        approval: Annotated[_DeployApproval, Elicit("Provide deployment details")],
        mcp_context: NamedDependency[MCPRequestContext],
    ) -> "MCPInputRequiredResult | dict[str, Any]":
        nonlocal executed
        if challenge := confirm_tool_call(
            f"Confirm deploy to {env}?", confirmation_id=f"deploy:{env}", context=mcp_context
        ):
            return challenge
        executed += 1
        return {"env": env, "approved": approval.approved, "reason": approval.reason}

    app = Litestar(
        route_handlers=[deploy_confirmed],
        plugins=[LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))],
        middleware=[_TrustedOwnerMiddleware()],
    )
    meta: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
    base_params = {"name": "deploy_confirmed", "arguments": {"env": "prod"}, "_meta": meta}

    with TestClient(app) as client:
        round1 = mcp_post(client, "tools/call", base_params).json()["result"]
        assert round1["resultType"] == "input_required"
        assert "approval" in round1["inputRequests"]
        assert executed == 0

        round2 = mcp_post(
            client,
            "tools/call",
            {
                **base_params,
                "requestState": round1["requestState"],
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True, "reason": "ok"}}},
            },
            msg_id=2,
        ).json()["result"]
        assert round2["resultType"] == "input_required"
        assert "confirmation" in round2["inputRequests"]
        assert executed == 0

        declined_confirm = mcp_post(
            client,
            "tools/call",
            {
                **base_params,
                "requestState": round2["requestState"],
                "inputResponses": {"confirmation": {"action": "decline"}},
            },
            msg_id=3,
        )
        assert declined_confirm.json()["error"]["code"] == INVALID_PARAMS
        assert executed == 0

        round1_b = mcp_post(client, "tools/call", base_params, msg_id=4).json()["result"]
        round2_b = mcp_post(
            client,
            "tools/call",
            {
                **base_params,
                "requestState": round1_b["requestState"],
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True, "reason": "ok"}}},
            },
            msg_id=5,
        ).json()["result"]
        round3 = mcp_post(
            client,
            "tools/call",
            {
                **base_params,
                "requestState": round2_b["requestState"],
                "inputResponses": {"confirmation": {"action": "accept", "content": {"confirm": True}}},
            },
            msg_id=6,
        ).json()["result"]
        assert round3["structuredContent"] == {"env": "prod", "approved": True, "reason": "ok"}
        assert executed == 1


@pytest.mark.parametrize("tool_kind", ["core_tool", "standalone_mcp"])
def test_declarative_elicit_end_to_end_across_tool_and_standalone_mcp(tool_kind: str) -> None:
    """Verify declarative Elicit works end-to-end on @tool and standalone @mcp.tool handlers."""
    meta: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}

    if tool_kind == "core_tool":

        @tool("elicit_core")
        async def elicit_core(
            target: str,
            approval: Annotated[_DeployApproval, Elicit("Approve core tool?")],
        ) -> dict[str, Any]:
            return {"target": target, "approved": approval.approved}

        plugin = LitestarMCP(MCPConfig(tool_request_state=MCPRequestStateConfig()))
        plugin.register_tool(elicit_core)
        app = Litestar(plugins=[plugin], middleware=[_TrustedOwnerMiddleware()])
        tool_name = "elicit_core"
    else:
        mcp = MCP(
            "elicit-standalone",
            config=MCPConfig(tool_request_state=MCPRequestStateConfig()),
            middleware=[_TrustedOwnerMiddleware()],
        )

        @mcp.tool("elicit_standalone")
        async def elicit_standalone(
            target: str,
            approval: Annotated[_DeployApproval, Elicit("Approve standalone tool?")],
        ) -> dict[str, Any]:
            return {"target": target, "approved": approval.approved}

        app = mcp.app
        tool_name = "elicit_standalone"

    with TestClient(app) as client:
        first = mcp_post(
            client,
            "tools/call",
            {"name": tool_name, "arguments": {"target": "edge"}, "_meta": meta},
        ).json()["result"]
        assert first["resultType"] == "input_required"
        assert "approval" in first["inputRequests"]

        second = mcp_post(
            client,
            "tools/call",
            {
                "name": tool_name,
                "arguments": {"target": "edge"},
                "requestState": first["requestState"],
                "inputResponses": {"approval": {"action": "accept", "content": {"approved": True}}},
                "_meta": meta,
            },
            msg_id=2,
        ).json()["result"]
        assert second["structuredContent"] == {"target": "edge", "approved": True}

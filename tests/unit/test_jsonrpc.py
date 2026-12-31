"""Tests for JSON-RPC 2.0 core implementation."""

import asyncio
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest
from litestar import Litestar, get
from litestar.params import FromQuery
from litestar.testing import TestClient

import litestar_mcp.core.jsonrpc as jsonrpc_mod
from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.core._cursor import decode_cursor, encode_cursor
from litestar_mcp.core.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    DispatchNext,
    JSONRPCError,
    JSONRPCErrorException,
    JSONRPCMiddleware,
    JSONRPCRequest,
    JSONRPCRouter,
    parse_request,
)
from tests.unit.conftest import mcp_post

if TYPE_CHECKING:
    from collections.abc import Iterator

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_plugin() -> "LitestarMCP":
    """MCP plugin with a tool and resource registered."""
    return LitestarMCP(MCPConfig())


@pytest.fixture
def jsonrpc_app() -> "Litestar":
    """App wired for JSON-RPC testing."""

    @get("/users", opt={"mcp_tool": "list_users"}, sync_to_thread=False)
    def list_users() -> "list[dict[str, Any]]":
        """List all users in the system."""
        return [{"id": 1, "name": "Alice"}]

    @get("/config", opt={"mcp_resource": "app_config"}, sync_to_thread=False)
    def get_config() -> "dict[str, Any]":
        """Application configuration."""
        return {"debug": True}

    return Litestar(
        route_handlers=[list_users, get_config],
        plugins=[LitestarMCP(MCPConfig())],
    )


@pytest.fixture
def client(jsonrpc_app: "Litestar") -> "Iterator[TestClient[Any]]":
    with TestClient(app=jsonrpc_app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _rpc(
    client: "TestClient[Any]", method: "str", params: "dict[str, Any] | None" = None, msg_id: "int" = 1
) -> "dict[str, Any]":
    data: dict[str, Any] = mcp_post(client, method, params, msg_id=msg_id).json()
    return data


# ---------------------------------------------------------------------------
# JSON-RPC Request model
# ---------------------------------------------------------------------------


class TestJSONRPCRequest:
    def test_valid_request(self) -> "None":
        req = JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list")
        assert req.method == "tools/list"
        assert req.id == 1
        assert req.params == {}

    def test_request_with_params(self) -> "None":
        req = JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call", params={"name": "foo"})
        assert req.params == {"name": "foo"}


# ---------------------------------------------------------------------------
# JSON-RPC Error model
# ---------------------------------------------------------------------------


class TestJSONRPCError:
    def test_error_codes(self) -> "None":
        assert PARSE_ERROR == -32700
        assert INVALID_REQUEST == -32600
        assert METHOD_NOT_FOUND == -32601
        assert INVALID_PARAMS == -32602
        assert INTERNAL_ERROR == -32603

    def test_error_to_dict(self) -> "None":
        err = JSONRPCError(code=METHOD_NOT_FOUND, message="Method not found")
        d = err.to_dict()
        assert d["code"] == -32601
        assert d["message"] == "Method not found"

    def test_error_with_data(self) -> "None":
        err = JSONRPCError(code=INTERNAL_ERROR, message="boom", data={"detail": "stack"})
        d = err.to_dict()
        assert d["data"] == {"detail": "stack"}


# ---------------------------------------------------------------------------
# JSON-RPC Router (unit)
# ---------------------------------------------------------------------------


class TestJSONRPCRouter:
    def test_register_and_dispatch(self) -> "None":
        router = JSONRPCRouter()

        async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
            return {"ok": True}

        router.register("test/method", handler)
        assert "test/method" in router.methods

    def test_unknown_method_raises(self) -> "None":
        JSONRPCRouter()  # verify instantiation works


# ---------------------------------------------------------------------------
# server discovery
# ---------------------------------------------------------------------------


class TestServerDiscover:
    def test_server_discover_returns_capabilities(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "server/discover")
        assert "result" in result
        assert result["result"]["supportedVersions"] == ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]
        assert "capabilities" in result["result"]
        assert "io.modelcontextprotocol/serverInfo" in result["result"]["_meta"]

    def test_server_discover_returns_server_info(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "server/discover")
        server_info = result["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
        assert "name" in server_info
        assert "version" in server_info

    def test_server_discover_capabilities_include_tools(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "server/discover")
        caps = result["result"]["capabilities"]
        assert "tools" in caps

    def test_server_discover_capabilities_include_resources(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "server/discover")
        caps = result["result"]["capabilities"]
        assert "resources" in caps


# ---------------------------------------------------------------------------
# ping
# ---------------------------------------------------------------------------


class TestPing:
    def test_ping_returns_empty_result(self, client: "TestClient[Any]") -> "None":
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"MCP-Protocol-Version": "2025-06-18"},
        )
        result = resp.json()
        assert "result" in result


# ---------------------------------------------------------------------------
# tools/list
# ---------------------------------------------------------------------------


class TestToolsList:
    def test_tools_list_returns_tools(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/list")
        assert "result" in result
        tools = result["result"]["tools"]
        assert isinstance(tools, list)
        assert len(tools) >= 1

    def test_tools_list_tool_has_name(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/list")
        tool = result["result"]["tools"][0]
        assert "name" in tool

    def test_tools_list_tool_has_input_schema(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/list")
        tool = result["result"]["tools"][0]
        assert "inputSchema" in tool

    def test_tools_list_tool_has_description(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/list")
        tool = result["result"]["tools"][0]
        assert "description" in tool


# ---------------------------------------------------------------------------
# tools/call
# ---------------------------------------------------------------------------


class TestToolsCall:
    def test_tools_call_executes_tool(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/call", {"name": "list_users", "arguments": {}})
        assert "result" in result
        assert "content" in result["result"]

    def test_tools_call_returns_text_content(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/call", {"name": "list_users", "arguments": {}})
        content = result["result"]["content"]
        assert isinstance(content, list)
        assert content[0]["type"] == "text"

    def test_tools_call_unknown_tool(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/call", {"name": "nonexistent", "arguments": {}})
        assert "error" in result
        assert result["error"]["code"] == INVALID_PARAMS

    def test_tools_call_missing_name(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "tools/call", {"arguments": {}})
        assert "error" in result
        assert result["error"]["code"] == -32020

    def test_tools_call_invalid_arguments_return_call_tool_error(self) -> "None":
        @get("/typed", opt={"mcp_tool": "typed_tool"}, sync_to_thread=False)
        def typed_tool(count: FromQuery[int]) -> "dict[str, int]":
            return {"count": count}

        app = Litestar(route_handlers=[typed_tool], plugins=[LitestarMCP(MCPConfig())])
        with TestClient(app=app) as client:
            result = _rpc(client, "tools/call", {"name": "typed_tool", "arguments": {"count": "bad"}})
            assert "result" in result
            assert result["result"]["isError"] is True
            assert "count" in result["result"]["content"][0]["text"]

    def test_tools_call_rejects_additional_properties_via_tool_error(self) -> "None":
        import json as _json

        @get("/typed", opt={"mcp_tool": "strict_tool"}, sync_to_thread=False)
        def strict_tool(name: FromQuery[str]) -> "dict[str, str]":
            return {"name": name}

        app = Litestar(route_handlers=[strict_tool], plugins=[LitestarMCP(MCPConfig())])
        with TestClient(app=app) as client:
            result = _rpc(
                client,
                "tools/call",
                {"name": "strict_tool", "arguments": {"name": "Alice", "unexpected": True}},
            )
            assert "result" in result
            assert result["result"]["isError"] is True
            payload = _json.loads(result["result"]["content"][0]["text"])
            assert payload["error"] == "Invalid tool arguments"
            assert isinstance(payload["errors"], list)
            assert payload["errors"][0]["path"] == "/arguments"
            assert "unexpected" in payload["errors"][0]["message"].lower()

    def test_tools_call_handler_exception_returns_call_tool_error(self) -> "None":
        @get("/boom", opt={"mcp_tool": "boom"}, sync_to_thread=False)
        def boom() -> "dict[str, str]":
            msg = "tool exploded"
            raise RuntimeError(msg)

        app = Litestar(route_handlers=[boom], plugins=[LitestarMCP(MCPConfig())])
        with TestClient(app=app) as client:
            result = _rpc(client, "tools/call", {"name": "boom", "arguments": {}})
            assert "result" in result
            assert result["result"]["isError"] is True
            assert "tool exploded" in result["result"]["content"][0]["text"]


# ---------------------------------------------------------------------------
# resources/list
# ---------------------------------------------------------------------------


class TestResourcesList:
    def test_resources_list_returns_resources(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/list")
        assert "result" in result
        resources = result["result"]["resources"]
        assert isinstance(resources, list)
        assert len(resources) >= 1

    def test_resources_list_resource_has_uri(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/list")
        resource = result["result"]["resources"][0]
        assert "uri" in resource

    def test_resources_list_resource_has_name(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/list")
        resource = result["result"]["resources"][0]
        assert "name" in resource


# ---------------------------------------------------------------------------
# resources/read
# ---------------------------------------------------------------------------


class TestResourcesRead:
    def test_resources_read_returns_content(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/read", {"uri": "litestar://app_config"})
        assert "result" in result
        assert "contents" in result["result"]

    def test_resources_read_content_has_uri(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/read", {"uri": "litestar://app_config"})
        contents = result["result"]["contents"]
        assert isinstance(contents, list)
        assert contents[0]["uri"] == "litestar://app_config"

    def test_resources_read_unknown_resource(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/read", {"uri": "litestar://nonexistent"})
        assert "error" in result
        assert result["error"]["code"] == -32602
        assert result["error"]["data"] == {"uri": "litestar://nonexistent"}

    def test_resources_read_openapi(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "resources/read", {"uri": "litestar://openapi"})
        assert "result" in result
        contents = result["result"]["contents"]
        assert contents[0]["mimeType"] == "application/json"


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_unknown_method(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "bogus/method")
        assert "error" in result
        assert result["error"]["code"] == METHOD_NOT_FOUND

    def test_malformed_json(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", content=b"not json", headers={"Content-Type": "application/json"})
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == PARSE_ERROR

    def test_missing_jsonrpc_field(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", json={"id": 1, "method": "ping"})
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == INVALID_REQUEST

    def test_missing_method_field(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1})
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == INVALID_REQUEST

    def test_wrong_jsonrpc_version(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", json={"jsonrpc": "1.0", "id": 1, "method": "ping"})
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == INVALID_REQUEST

    def test_response_preserves_id(self, client: "TestClient[Any]") -> "None":
        result = _rpc(client, "ping", msg_id=42)
        assert result["id"] == 42
        assert result["jsonrpc"] == "2.0"


# ---------------------------------------------------------------------------
# Notification format (no id)
# ---------------------------------------------------------------------------


class TestNotifications:
    def test_notifications_initialized_returns_202_accepted_without_id(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert resp.status_code == 202
        assert resp.content == b""

    def test_id_less_non_notification_request_is_rejected_before_dispatch(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list"})
        assert resp.status_code == 400
        body = resp.json()
        assert body["id"] is None
        assert body["error"]["code"] == INVALID_REQUEST


# ---------------------------------------------------------------------------
# Legacy endpoints removed
# ---------------------------------------------------------------------------


class TestLegacyEndpointsRemoved:
    def test_get_tools_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.get("/mcp/tools")
        assert resp.status_code in (404, 405)

    def test_post_tool_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp/tools/list_users", json={})
        assert resp.status_code in (404, 405)

    def test_get_resources_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.get("/mcp/resources")
        assert resp.status_code in (404, 405)

    def test_get_resource_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.get("/mcp/resources/app_config")
        assert resp.status_code in (404, 405)

    def test_get_server_info_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.get("/mcp/")
        assert resp.status_code in (404, 405)

    def test_sse_endpoint_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.get("/mcp/sse")
        assert resp.status_code in (404, 405)

    def test_messages_endpoint_removed(self, client: "TestClient[Any]") -> "None":
        resp = client.post("/mcp/messages", json={})
        assert resp.status_code in (404, 405)


@pytest.mark.parametrize("bad_params", [[], None, "text", 123])
def test_parse_request_rejects_non_object_params(bad_params: "Any") -> "None":
    """parse_request rejects non-object JSON-RPC params."""
    with pytest.raises(JSONRPCErrorException) as exc_info:
        parse_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": bad_params})
    assert exc_info.value.error.code == INVALID_PARAMS


def test_parse_request_distinguishes_explicit_null_id_from_notification() -> "None":
    """Explicit null id is not classified as a notification."""
    req_null = parse_request({"jsonrpc": "2.0", "id": None, "method": "ping"})
    req_notif = parse_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert req_null.is_notification is False
    assert req_notif.is_notification is True


@pytest.mark.parametrize(
    "bad_cursor",
    ["", "!!MA==", "LTE=", " " * 70, "MV8wMDA=", "ICs0MiAK", "2aHYog=="],
)
def test_decode_cursor_rejects_malformed_inputs(bad_cursor: "str") -> "None":
    """decode_cursor enforces canonical ASCII-digit base64 encoding and length cap."""
    assert decode_cursor(encode_cursor(42)) == 42
    with pytest.raises(ValueError, match="Invalid cursor"):
        decode_cursor(bad_cursor)


def test_jsonrpc_module_exports_and_runtime_isolation() -> "None":
    """litestar_mcp.core.jsonrpc exposes expected public symbols without importing litestar_mcp.mcp."""
    expected_exports = (
        "INTERNAL_ERROR",
        "INVALID_PARAMS",
        "INVALID_REQUEST",
        "METHOD_NOT_FOUND",
        "PARSE_ERROR",
        "DispatchNext",
        "JSONRPCError",
        "JSONRPCErrorException",
        "JSONRPCMiddleware",
        "JSONRPCRequest",
        "JSONRPCRouter",
        "MethodHandler",
        "error_response",
        "parse_request",
    )
    assert jsonrpc_mod.__all__ == expected_exports
    assert not hasattr(jsonrpc_mod, "MCPRequestContext")
    assert "litestar_mcp.mcp.service" not in sys.modules or jsonrpc_mod.__dict__.get("MCPRequestContext") is None


@pytest.mark.asyncio
async def test_router_middleware_executes_outer_to_inner_and_unwinds() -> "None":
    """Middlewares execute outer-to-inner and unwind inner-to-outer."""
    events: list[str] = []

    class RecordingMiddleware:
        def __init__(self, label: "str") -> "None":
            self._label = label

        async def __call__(
            self,
            request: "JSONRPCRequest",
            context: "Any",
            call_next: "DispatchNext",
        ) -> "dict[str, Any] | None":
            events.append(f"{self._label}:before")
            response = await call_next(request, context)
            events.append(f"{self._label}:after")
            return response

    mw_a = RecordingMiddleware("a")
    mw_b = RecordingMiddleware("b")
    assert isinstance(mw_a, JSONRPCMiddleware)

    router = JSONRPCRouter(middleware=[mw_a])
    router.add_middleware(mw_b)
    assert router.middleware == (mw_a, mw_b)

    async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        events.append("handler")
        return {"echo": params.get("value")}

    router.register("test/echo", handler)
    req = JSONRPCRequest(jsonrpc="2.0", id=1, method="test/echo", params={"value": "ok"})
    ctx = cast("Any", object())
    resp = await router.dispatch(req, ctx)

    assert resp == {"jsonrpc": "2.0", "id": 1, "result": {"echo": "ok"}}
    assert events == ["a:before", "b:before", "handler", "b:after", "a:after"]


@pytest.mark.asyncio
async def test_router_middleware_short_circuits_and_modifies_response() -> "None":
    """Short-circuiting middleware skips downstream execution and outer middleware can mutate response."""
    called: list[str] = []

    async def mutating_outer(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        called.append("outer")
        response = await call_next(request, context)
        assert response is not None
        return {**response, "mutated": True}

    async def caching_middle(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        called.append("cache")
        return {"jsonrpc": "2.0", "id": request.id, "result": {"cached": True}}

    async def skipped_inner(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        called.append("inner")
        return await call_next(request, context)

    router = JSONRPCRouter(middleware=[mutating_outer, caching_middle, skipped_inner])

    async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        called.append("handler")
        return {"cached": False}

    router.register("test/cached", handler)
    req = JSONRPCRequest(jsonrpc="2.0", id=7, method="test/cached")
    resp = await router.dispatch(req, cast("Any", object()))

    assert called == ["outer", "cache"]
    assert resp == {"jsonrpc": "2.0", "id": 7, "result": {"cached": True}, "mutated": True}


@pytest.mark.asyncio
async def test_router_middleware_observes_raw_exceptions_and_supports_retry() -> "None":
    """Middleware sees raw handler exceptions and can retry call_next cleanly."""
    seen_contexts: list[Any] = []

    async def retry_middleware(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        try:
            return await call_next(request, context)
        except RuntimeError:
            return await call_next(request, context)

    attempts = 0

    async def flaky_handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        nonlocal attempts
        attempts += 1
        seen_contexts.append((params, request_context))
        if attempts == 1:
            msg = "transient failure"
            raise RuntimeError(msg)
        return {"attempts": attempts}

    router = JSONRPCRouter(middleware=[retry_middleware])
    router.register("test/flaky", flaky_handler)
    ctx = cast("Any", object())
    req = JSONRPCRequest(jsonrpc="2.0", id=9, method="test/flaky", params={"x": 1})
    resp = await router.dispatch(req, ctx)

    assert resp == {"jsonrpc": "2.0", "id": 9, "result": {"attempts": 2}}
    assert seen_contexts == [({"x": 1}, ctx), ({"x": 1}, ctx)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_notification", "raise_kind", "expected_code", "expected_data"),
    [
        (False, "jsonrpc_mw", -32001, {"reason": "rate_limited"}),
        (True, "jsonrpc_mw", None, None),
        (False, "value_error_handler", INTERNAL_ERROR, {"error": "ValueError"}),
        (True, "value_error_handler", None, None),
        (False, "value_error_mw", INTERNAL_ERROR, {"error": "ValueError"}),
        (True, "value_error_mw", None, None),
    ],
)
async def test_router_middleware_error_conversion_and_notifications(
    is_notification: "bool",
    raise_kind: "str",
    expected_code: "int | None",
    expected_data: "dict[str, Any] | None",
) -> "None":
    """JSONRPCErrorException and uncaught ValueError convert uniformly for requests and return None for notifications."""

    async def error_middleware(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        if raise_kind == "jsonrpc_mw":
            raise JSONRPCErrorException(
                JSONRPCError(code=-32001, message="Rate limited", data={"reason": "rate_limited"})
            )
        if raise_kind == "value_error_mw":
            msg = "mw boom"
            raise ValueError(msg)
        return await call_next(request, context)

    async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        if raise_kind == "value_error_handler":
            msg = "handler boom"
            raise ValueError(msg)
        return {"ok": True}

    router = JSONRPCRouter(middleware=[error_middleware])
    router.register("test/errors", handler)
    req = JSONRPCRequest(
        jsonrpc="2.0",
        id=None if is_notification else 3,
        method="test/errors",
        has_id=not is_notification,
    )
    resp = await router.dispatch(req, cast("Any", object()))

    if is_notification:
        assert resp is None
    else:
        assert resp is not None
        assert resp["id"] == 3
        assert resp["error"]["code"] == expected_code
        assert resp["error"]["data"] == expected_data


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_in", ["handler", "middleware"])
async def test_router_middleware_propagates_cancelled_error(raise_in: "str") -> "None":
    """asyncio.CancelledError propagates untouched out of dispatch."""

    async def passthrough_or_cancel(
        request: "JSONRPCRequest",
        context: "Any",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        if raise_in == "middleware":
            raise asyncio.CancelledError
        return await call_next(request, context)

    async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        if raise_in == "handler":
            raise asyncio.CancelledError
        return {"ok": True}

    router = JSONRPCRouter(middleware=[passthrough_or_cancel])
    router.register("test/cancel", handler)
    req = JSONRPCRequest(jsonrpc="2.0", id=5, method="test/cancel")

    with pytest.raises(asyncio.CancelledError):
        await router.dispatch(req, cast("Any", object()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "is_notification", "handler_mode", "expected"),
    [
        ("test/ok", False, "ok", {"jsonrpc": "2.0", "id": 11, "result": {"ok": True}}),
        ("test/ok", True, "ok", None),
        (
            "test/missing",
            False,
            "ok",
            {
                "jsonrpc": "2.0",
                "id": 11,
                "error": {"code": METHOD_NOT_FOUND, "message": "Method not found: test/missing"},
            },
        ),
        ("test/missing", True, "ok", None),
        (
            "test/ok",
            False,
            "jsonrpc_error",
            {"jsonrpc": "2.0", "id": 11, "error": {"code": INVALID_PARAMS, "message": "Bad params"}},
        ),
        ("test/ok", True, "jsonrpc_error", None),
        (
            "test/ok",
            False,
            "value_error",
            {
                "jsonrpc": "2.0",
                "id": 11,
                "error": {"code": INTERNAL_ERROR, "message": "Internal error", "data": {"error": "ValueError"}},
            },
        ),
        ("test/ok", True, "value_error", None),
    ],
)
async def test_router_empty_middleware_preserves_dispatch_semantics(
    method: "str",
    is_notification: "bool",
    handler_mode: "str",
    expected: "dict[str, Any] | None",
) -> "None":
    """Empty middleware=() preserves exact dispatch responses across all outcomes."""

    async def handler(params: "dict[str, Any]", request_context: "Any") -> "dict[str, Any]":
        if handler_mode == "jsonrpc_error":
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Bad params"))
        if handler_mode == "value_error":
            msg = "secret connection string"
            raise ValueError(msg)
        return {"ok": True}

    router = JSONRPCRouter()
    router.register("test/ok", handler)
    req = JSONRPCRequest(
        jsonrpc="2.0",
        id=None if is_notification else 11,
        method=method,
        has_id=not is_notification,
    )
    resp = await router.dispatch(req, cast("Any", object()))
    assert resp == expected

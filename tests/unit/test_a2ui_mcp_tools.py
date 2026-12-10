"""Unit tests for A2UI v1.0 dual-UI `tools/list`, `structuredContentSurfaceId`, and reserved `a2ui_*` tools."""

from typing import Any

import pytest
from litestar import Litestar, get
from litestar.testing import AsyncTestClient

from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.config import A2UI_EXTENSION, A2UI_MIME_TYPE, UI_EXTENSION, UI_MIME_TYPE, A2UIConfig
from litestar_mcp.mcp.executor import MCPToolErrorResult
from litestar_mcp.mcp.service import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    MCPRequestContext,
    get_mcp_request_context,
)
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_PROTOCOL_VERSION,
    A2UI_RENDERER_DATA_MODEL_META_KEY,
    A2UI_RESERVED_TOOLS,
    A2UICreateSurface,
    A2UIMessage,
    a2ui_reserved_tool_schemas,
    a2ui_tool_meta,
    a2ui_tool_result,
)
from tests.unit.conftest import mcp_post_async

SAMPLE_MESSAGE = A2UIMessage(
    create_surface=A2UICreateSurface(
        surface_id="order_card",
        catalog_id=A2UI_BASIC_CATALOG_ID,
        components=[{"id": "root", "component": "Text", "text": "Order #42"}],
        data_model={"orderId": "42"},
    )
)


async def _init_2025_session(
    client: AsyncTestClient[Any],
    *,
    capabilities: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str]]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": capabilities or {},
                "clientInfo": {"name": "a2ui-tools-client", "version": "1.0.0"},
            },
        },
    )
    assert resp.status_code == 200
    session_id = resp.headers["mcp-session-id"]
    return session_id, {"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": session_id}


@pytest.mark.asyncio
async def test_dual_ui_tool_listing_exposes_both_a2ui_and_sep1865_meta() -> None:
    """Expose both `_meta['org.a2ui/ui']` and `_meta['ui']` on dual-annotated tools without collision."""

    @get(
        "/order-card",
        mcp_tool="order_card",
        mcp_tool_meta=a2ui_tool_meta(
            resource_uri="a2ui://cards/order",
            mcp_app_resource_uri="ui://cards/order.html",
            structured_content_surface_id="order_card",
        ),
        sync_to_thread=False,
    )
    def order_card() -> dict[str, str]:
        return {"orderId": "42"}

    @get(
        "/report-view",
        mcp_tool="report_view",
        mcp_tool_meta={
            A2UI_EXTENSION: {"resourceUri": "a2ui://reports/view", "mimeType": A2UI_MIME_TYPE},
            "ui": {"resourceUri": "ui://reports/view.html"},
        },
        sync_to_thread=False,
    )
    def report_view() -> dict[str, str]:
        return {"report": "ok"}

    app = Litestar(route_handlers=[order_card, report_view], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        resp = await mcp_post_async(client, "tools/list", {})
        assert resp.status_code == 200
        tools_by_name = {tool["name"]: tool for tool in resp.json()["result"]["tools"]}

    assert tools_by_name["order_card"]["_meta"] == {
        A2UI_EXTENSION: {
            "resourceUri": "a2ui://cards/order",
            "mimeType": A2UI_MIME_TYPE,
            "structuredContentSurfaceId": "order_card",
        },
        "ui": {"resourceUri": "ui://cards/order.html"},
    }
    assert tools_by_name["report_view"]["_meta"] == {
        A2UI_EXTENSION: {
            "resourceUri": "a2ui://reports/view",
            "mimeType": A2UI_MIME_TYPE,
        },
        "ui": {"resourceUri": "ui://reports/view.html"},
    }


@pytest.mark.asyncio
async def test_per_call_a2ui_result_channels_and_surface_id_propagation() -> None:
    """Deliver A2UI per-call channels and auto-bind `structuredContentSurfaceId` on dict results."""
    explicit_meta_result = a2ui_tool_result(
        [SAMPLE_MESSAGE],
        text_fallback="Order #42 summary",
        structured_content={"orderId": "42", "total": 99},
        embed_resource_uri="a2ui://cards/order",
    )

    @get(
        "/explicit-result",
        mcp_tool="explicit_result",
        mcp_tool_meta=a2ui_tool_meta(structured_content_surface_id="default_card"),
        sync_to_thread=False,
    )
    def explicit_result() -> Any:
        return explicit_meta_result

    @get(
        "/override-surface",
        mcp_tool="override_surface",
        mcp_tool_meta=a2ui_tool_meta(structured_content_surface_id="default_card"),
        sync_to_thread=False,
    )
    def override_surface() -> Any:
        return a2ui_tool_result(
            [SAMPLE_MESSAGE],
            text_fallback="Override summary",
            structured_content={"orderId": "42"},
            structured_content_surface_id="explicit_card",
        )

    @get(
        "/plain-dict-card",
        mcp_tool="plain_dict_card",
        mcp_tool_meta=a2ui_tool_meta(
            resource_uri="a2ui://cards/order",
            structured_content_surface_id="order_card",
        ),
        sync_to_thread=False,
    )
    def plain_dict_card() -> dict[str, Any]:
        return {"orderId": "42", "status": "shipped"}

    @get(
        "/plain-text-card",
        mcp_tool="plain_text_card",
        mcp_tool_meta=a2ui_tool_meta(structured_content_surface_id="order_card"),
        sync_to_thread=False,
    )
    def plain_text_card() -> str:
        return "just text"

    @get(
        "/failing-card",
        mcp_tool="failing_card",
        mcp_tool_meta=a2ui_tool_meta(structured_content_surface_id="order_card"),
        sync_to_thread=False,
    )
    def failing_card() -> dict[str, Any]:
        raise MCPToolErrorResult({"error": "failed"})

    app = Litestar(
        route_handlers=[explicit_result, override_surface, plain_dict_card, plain_text_card, failing_card],
        plugins=[LitestarMCP()],
    )
    async with AsyncTestClient(app=app) as client:
        explicit_resp = (
            await mcp_post_async(client, "tools/call", {"name": "explicit_result", "arguments": {}})
        ).json()["result"]
        override_resp = (
            await mcp_post_async(client, "tools/call", {"name": "override_surface", "arguments": {}})
        ).json()["result"]
        dict_resp = (await mcp_post_async(client, "tools/call", {"name": "plain_dict_card", "arguments": {}})).json()[
            "result"
        ]
        text_resp = (await mcp_post_async(client, "tools/call", {"name": "plain_text_card", "arguments": {}})).json()[
            "result"
        ]
        error_resp = (await mcp_post_async(client, "tools/call", {"name": "failing_card", "arguments": {}})).json()[
            "result"
        ]

    assert explicit_resp["isError"] is False
    assert explicit_resp["content"][0] == {"type": "text", "text": "Order #42 summary"}
    embedded = explicit_resp["content"][1]
    assert embedded["type"] == "resource"
    assert embedded["resource"]["uri"] == "a2ui://cards/order"
    assert embedded["resource"]["mimeType"] == A2UI_MIME_TYPE
    assert embedded["annotations"] == {"audience": ["user"]}
    decoded_embedded = decode_json(embedded["resource"]["text"])
    assert decoded_embedded[0]["version"] == A2UI_PROTOCOL_VERSION
    assert decoded_embedded[0]["createSurface"]["surfaceId"] == "order_card"
    assert explicit_resp["structuredContent"] == {"orderId": "42", "total": 99}
    assert explicit_resp["_meta"][A2UI_EXTENSION]["messages"] == decoded_embedded
    assert explicit_resp["_meta"][A2UI_EXTENSION]["structuredContentSurfaceId"] == "default_card"
    assert explicit_meta_result.meta is not None
    assert "structuredContentSurfaceId" not in explicit_meta_result.meta[A2UI_EXTENSION]

    assert override_resp["_meta"][A2UI_EXTENSION]["structuredContentSurfaceId"] == "explicit_card"

    assert dict_resp["isError"] is False
    assert decode_json(dict_resp["content"][0]["text"]) == {"orderId": "42", "status": "shipped"}
    assert dict_resp["structuredContent"] == {"orderId": "42", "status": "shipped"}
    assert dict_resp["_meta"][A2UI_EXTENSION]["structuredContentSurfaceId"] == "order_card"

    assert text_resp["content"] == [{"type": "text", "text": "just text"}]
    assert "structuredContent" not in text_resp
    assert A2UI_EXTENSION not in text_resp.get("_meta", {})

    assert error_resp["isError"] is True
    assert A2UI_EXTENSION not in error_resp.get("_meta", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "caps", "expected_names"),
    [
        ("2026-07-28", {}, {"public_tool"}),
        (
            "2026-07-28",
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}}},
            {"public_tool", "app_only_a2ui", "a2ui_action"},
        ),
        (
            "2026-07-28",
            {"extensions": {UI_EXTENSION: {"mimeTypes": [UI_MIME_TYPE]}}},
            {"public_tool", "app_only_a2ui", "a2ui_action"},
        ),
        ("2025-11-25", {}, {"public_tool"}),
        (
            "2025-11-25",
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}}},
            {"public_tool", "app_only_a2ui", "a2ui_action"},
        ),
        (
            "2025-11-25",
            {"extensions": {UI_EXTENSION: {"mimeTypes": [UI_MIME_TYPE]}}},
            {"public_tool", "app_only_a2ui", "a2ui_action"},
        ),
    ],
    ids=[
        "2026_no_ui_caps",
        "2026_a2ui_only_caps",
        "2026_sep1865_only_caps",
        "2025_no_ui_caps",
        "2025_a2ui_only_caps",
        "2025_sep1865_only_caps",
    ],
)
async def test_filter_app_only_tools_honors_a2ui_and_sep1865_capabilities(
    protocol: str,
    caps: dict[str, Any],
    expected_names: set[str],
) -> None:
    """Hide app-only and reserved `a2ui_*` tools when both UI capability extensions are absent."""

    @get("/public-tool", mcp_tool="public_tool", sync_to_thread=False)
    def public_tool() -> dict[str, str]:
        return {"ok": "1"}

    @get(
        "/app-only-a2ui",
        mcp_tool="app_only_a2ui",
        mcp_tool_meta=a2ui_tool_meta(resource_uri="a2ui://cards/app", visibility=["app"]),
        sync_to_thread=False,
    )
    def app_only_a2ui() -> dict[str, str]:
        return {"ok": "2"}

    def handle_action(args: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        return {"handled": args}

    cfg = MCPConfig(
        cache_scope="public",
        filter_app_only_tools=True,
        a2ui=A2UIConfig(action_handler=handle_action),
    )
    app = Litestar(route_handlers=[public_tool, app_only_a2ui], plugins=[LitestarMCP(cfg)])

    async with AsyncTestClient(app=app) as client:
        if protocol == "2026-07-28":
            resp = await mcp_post_async(
                client,
                "tools/list",
                {"_meta": {"io.modelcontextprotocol/clientCapabilities": caps}},
            )
        else:
            _, headers_2025 = await _init_2025_session(client, capabilities=caps)
            resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=headers_2025,
            )
            await client.delete("/mcp", headers=headers_2025)

    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["cacheScope"] == "private"
    tools_by_name = {tool["name"]: tool for tool in result["tools"]}
    assert set(tools_by_name) == expected_names
    if "a2ui_action" in tools_by_name:
        action_tool = tools_by_name["a2ui_action"]
        assert action_tool["_meta"][A2UI_EXTENSION]["visibility"] == ["app"]
        assert action_tool["_meta"]["ui"]["visibility"] == ["app"]
        assert action_tool["inputSchema"] == a2ui_reserved_tool_schemas()["a2ui_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", A2UI_RESERVED_TOOLS)
@pytest.mark.parametrize("handler_mode", ["sync", "async"])
async def test_reserved_a2ui_tools_capability_enforcement_and_dispatch(
    tool_name: str,
    handler_mode: str,
) -> None:
    """Enforce UI capability checks (-32021 / -32602) and invoke sync/async reserved handlers with live context."""
    observed: list[tuple[dict[str, Any], dict[str, Any] | None, MCPRequestContext | None]] = []

    def sync_handler(args: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        observed.append((args, ctx.a2ui_data_model, get_mcp_request_context()))
        return {"tool": tool_name, "dataModel": ctx.a2ui_data_model, "args": args}

    async def async_handler(args: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        observed.append((args, ctx.a2ui_data_model, get_mcp_request_context()))
        return {"tool": tool_name, "dataModel": ctx.a2ui_data_model, "args": args}

    callback = sync_handler if handler_mode == "sync" else async_handler
    a2ui_cfg = A2UIConfig(
        action_handler=callback if tool_name == "a2ui_action" else None,
        error_handler=callback if tool_name == "a2ui_error" else None,
        call_function_handler=callback if tool_name == "a2ui_call_function" else None,
        function_response_handler=callback if tool_name == "a2ui_function_response" else None,
    )
    app = Litestar(route_handlers=[], plugins=[LitestarMCP(MCPConfig(a2ui=a2ui_cfg))])
    sample_args = {"surfaceId": "s1", "name": "submit", "code": "E_FAIL", "functionCallId": "fn-1"}
    data_model = {"surfaceId": "s1", "count": 7}

    async with AsyncTestClient(app=app) as client:
        modern_denied = await mcp_post_async(
            client,
            "tools/call",
            {"name": tool_name, "arguments": sample_args},
        )
        assert modern_denied.status_code == 400
        modern_error = modern_denied.json()["error"]
        assert modern_error["code"] == MISSING_REQUIRED_CLIENT_CAPABILITY
        assert modern_error["data"]["requiredCapabilities"]["extensions"] == {A2UI_EXTENSION: {}}

        _, no_cap_headers = await _init_2025_session(client, capabilities={})
        legacy_denied = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": sample_args},
            },
            headers=no_cap_headers,
        )
        await client.delete("/mcp", headers=no_cap_headers)
        assert legacy_denied.status_code == 400
        legacy_error = legacy_denied.json()["error"]
        assert legacy_error["code"] == INVALID_PARAMS
        assert legacy_error["data"]["requiredCapabilities"]["extensions"] == {A2UI_EXTENSION: {}}

        modern_ok = await mcp_post_async(
            client,
            "tools/call",
            {
                "name": tool_name,
                "arguments": sample_args,
                "_meta": {
                    "io.modelcontextprotocol/clientCapabilities": {
                        "extensions": {A2UI_EXTENSION: {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}},
                    },
                    A2UI_RENDERER_DATA_MODEL_META_KEY: data_model,
                },
            },
        )
        assert modern_ok.status_code == 200
        modern_result = modern_ok.json()["result"]
        assert modern_result["isError"] is False
        assert modern_result["structuredContent"] == {
            "tool": tool_name,
            "dataModel": data_model,
            "args": sample_args,
        }

        _, a2ui_headers = await _init_2025_session(
            client,
            capabilities={"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}}},
        )
        legacy_a2ui_ok = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": sample_args},
            },
            headers=a2ui_headers,
        )
        await client.delete("/mcp", headers=a2ui_headers)
        assert legacy_a2ui_ok.status_code == 200
        assert legacy_a2ui_ok.json()["result"]["isError"] is False

        _, sep_headers = await _init_2025_session(
            client,
            capabilities={"extensions": {UI_EXTENSION: {"mimeTypes": [UI_MIME_TYPE]}}},
        )
        legacy_sep_ok = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": sample_args},
            },
            headers=sep_headers,
        )
        await client.delete("/mcp", headers=sep_headers)
        assert legacy_sep_ok.status_code == 200
        assert legacy_sep_ok.json()["result"]["isError"] is False

    assert len(observed) == 3
    assert observed[0][0] == sample_args
    assert observed[0][1] == data_model
    assert observed[0][2] is not None


@pytest.mark.asyncio
async def test_route_registered_reserved_tool_enforces_app_visibility_and_capabilities() -> None:
    """Enforce `visibility: ['app']`, override config handler, and reject non-UI calls on route-registered tools."""

    @get(
        "/custom-a2ui-action",
        mcp_tool="a2ui_action",
        mcp_tool_meta={
            A2UI_EXTENSION: {"visibility": ["model"]},
            "ui": {"resourceUri": "ui://panel/action.html", "visibility": ["model"]},
        },
        sync_to_thread=False,
    )
    def route_action(name: str, surface_id: str) -> dict[str, str]:
        return {"source": "route", "name": name, "surfaceId": surface_id}

    def config_action(args: dict[str, Any], ctx: MCPRequestContext) -> dict[str, str]:
        return {"source": "config"}

    cfg = MCPConfig(filter_app_only_tools=True, a2ui=A2UIConfig(action_handler=config_action))
    app = Litestar(route_handlers=[route_action], plugins=[LitestarMCP(cfg)])

    async with AsyncTestClient(app=app) as client:
        hidden_list = await mcp_post_async(client, "tools/list", {})
        assert hidden_list.status_code == 200
        assert hidden_list.json()["result"]["tools"] == []

        visible_list = await mcp_post_async(
            client,
            "tools/list",
            {
                "_meta": {
                    "io.modelcontextprotocol/clientCapabilities": {
                        "extensions": {A2UI_EXTENSION: {}},
                    },
                },
            },
        )
        assert visible_list.status_code == 200
        listed_tools = visible_list.json()["result"]["tools"]
        assert [tool["name"] for tool in listed_tools] == ["a2ui_action"]
        assert listed_tools[0]["_meta"] == {
            A2UI_EXTENSION: {"visibility": ["app"]},
            "ui": {"resourceUri": "ui://panel/action.html", "visibility": ["app"]},
        }

        denied_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": {"name": "click", "surface_id": "s1"}},
        )
        assert denied_resp.status_code == 400
        assert denied_resp.json()["error"]["code"] == MISSING_REQUIRED_CLIENT_CAPABILITY

        _, legacy_no_caps = await _init_2025_session(client, capabilities={})
        legacy_denied = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "a2ui_action", "arguments": {"name": "click", "surface_id": "s1"}},
            },
            headers=legacy_no_caps,
        )
        await client.delete("/mcp", headers=legacy_no_caps)
        assert legacy_denied.status_code == 400
        assert legacy_denied.json()["error"]["code"] == INVALID_PARAMS

        allowed_resp = await mcp_post_async(
            client,
            "tools/call",
            {
                "name": "a2ui_action",
                "arguments": {"name": "click", "surface_id": "s1"},
                "_meta": {
                    "io.modelcontextprotocol/clientCapabilities": {
                        "extensions": {A2UI_EXTENSION: {}},
                    },
                },
            },
        )
        assert allowed_resp.status_code == 200
        assert allowed_resp.json()["result"]["structuredContent"] == {
            "source": "route",
            "name": "click",
            "surfaceId": "s1",
        }


@pytest.mark.asyncio
async def test_unconfigured_reserved_tool_returns_tool_not_found() -> None:
    """Return `-32602` (`Tool not found`) for unconfigured reserved `a2ui_*` tools."""
    app = Litestar(route_handlers=[], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        resp = await mcp_post_async(client, "tools/call", {"name": "a2ui_action", "arguments": {}})
        assert resp.status_code == 400
        error = resp.json()["error"]
        assert error["code"] == INVALID_PARAMS
        assert error["message"] == "Tool not found: a2ui_action"


@pytest.mark.asyncio
async def test_reserved_a2ui_handler_edge_cases() -> None:
    """Handle non-dict arguments, `MCPToolErrorResult`, generic exceptions, JSON-RPC errors, and `enabled=False`."""

    def error_action(args: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        mode = args.get("mode")
        if mode == "tool_error":
            raise MCPToolErrorResult({"error": "domain failure"})
        if mode == "jsonrpc_error":
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="explicit rpc failure"))
        if mode == "exception":
            msg = "boom"
            raise RuntimeError(msg)
        return {"ok": True}

    a2ui_caps_meta: dict[str, Any] = {
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {A2UI_EXTENSION: {}}}
    }
    enabled_app = Litestar(
        route_handlers=[],
        plugins=[LitestarMCP(MCPConfig(a2ui=A2UIConfig(action_handler=error_action)))],
    )
    async with AsyncTestClient(app=enabled_app) as client:
        non_dict_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": ["not-an-object"], "_meta": a2ui_caps_meta},
        )
        assert non_dict_resp.status_code == 200
        assert non_dict_resp.json()["result"]["isError"] is True
        assert decode_json(non_dict_resp.json()["result"]["content"][0]["text"]) == {
            "error": "Tool arguments must be an object"
        }

        tool_err_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": {"mode": "tool_error"}, "_meta": a2ui_caps_meta},
        )
        assert tool_err_resp.status_code == 200
        assert tool_err_resp.json()["result"]["isError"] is True
        assert decode_json(tool_err_resp.json()["result"]["content"][0]["text"]) == {"error": "domain failure"}

        exc_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": {"mode": "exception"}, "_meta": a2ui_caps_meta},
        )
        assert exc_resp.status_code == 200
        assert exc_resp.json()["result"]["isError"] is True
        assert decode_json(exc_resp.json()["result"]["content"][0]["text"]) == {"error": "boom"}

        rpc_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": {"mode": "jsonrpc_error"}, "_meta": a2ui_caps_meta},
        )
        assert rpc_resp.status_code == 400
        assert rpc_resp.json()["error"]["code"] == INVALID_PARAMS
        assert rpc_resp.json()["error"]["message"] == "explicit rpc failure"

    disabled_app = Litestar(
        route_handlers=[],
        plugins=[LitestarMCP(MCPConfig(a2ui=A2UIConfig(enabled=False, action_handler=error_action)))],
    )
    async with AsyncTestClient(app=disabled_app) as client:
        list_resp = await mcp_post_async(
            client,
            "tools/list",
            {"_meta": a2ui_caps_meta},
        )
        assert list_resp.status_code == 200
        assert list_resp.json()["result"]["tools"] == []

        call_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "a2ui_action", "arguments": {}, "_meta": a2ui_caps_meta},
        )
        assert call_resp.status_code == 400
        assert call_resp.json()["error"]["code"] == INVALID_PARAMS
        assert call_resp.json()["error"]["message"] == "Tool not found: a2ui_action"

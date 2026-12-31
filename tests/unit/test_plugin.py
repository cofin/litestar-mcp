"""Tests for LitestarMCP integration."""

import asyncio
import json
import logging
from typing import Any

import pytest
from litestar import Litestar, Router, get, post
from litestar.exceptions import ImproperlyConfiguredException
from litestar.openapi.config import OpenAPIConfig
from litestar.params import FromPath, FromQuery, JSONBody
from litestar.response import ServerSentEvent
from litestar.routes import HTTPRoute
from litestar.testing import AsyncTestClient, TestClient

from litestar_mcp import LitestarMCP, SkillController, Tool, mcp_resource, mcp_tool, prompt, tool
from litestar_mcp.core import _typing
from litestar_mcp.mcp.config import MCPConfig
from litestar_mcp.mcp.routes import MCPController
from litestar_mcp.mcp.service import TASKS_EXTENSION
from litestar_mcp.utils import get_handler_function, get_mcp_metadata
from tests.unit.conftest import mcp_post, mcp_post_async


def _rpc(client: "TestClient[Any]", method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
    data: dict[str, Any] = mcp_post(client, method, params).json()
    return data


def _openapi_paths(app: "Litestar") -> "set[str]":
    with TestClient(app=app) as client:
        return set(client.get("/schema/openapi.json").json()["paths"])


def _http_handler_opts(app: "Litestar", path: "str") -> "list[dict[str, Any]]":
    route = next(route for route in app.routes if isinstance(route, HTTPRoute) and route.path == path)
    opts = [
        dict(handler.opt)
        for handler in route.route_handlers
        if getattr(handler, "http_methods", set()) & {"GET", "POST"}
    ]
    assert opts
    return opts


class TestLitestarMCP:
    """Test suite for LitestarMCP."""

    def test_plugin_initialization_default(self) -> "None":
        plugin = LitestarMCP()
        assert plugin.config.base_path == "/mcp"

    def test_plugin_initialization_custom(self) -> "None":
        config = MCPConfig(base_path="/api/mcp")
        plugin = LitestarMCP(config)
        assert plugin.config.base_path == "/api/mcp"

    def test_plugin_discovers_mcp_routes(self) -> "None":
        @get("/users", opt={"mcp_tool": "list_users"})
        async def get_users() -> "list[dict[str, Any]]":
            return [{"id": 1, "name": "Alice"}]

        @get("/config", opt={"mcp_resource": "app_config"})
        async def get_config() -> "dict[str, Any]":
            return {"debug": True}

        @get("/regular")
        async def regular_route() -> "dict[str, Any]":
            return {"message": "regular"}

        plugin = LitestarMCP()
        Litestar(plugins=[plugin], route_handlers=[get_users, get_config, regular_route])

        assert "list_users" in plugin.discovered_tools
        assert "app_config" in plugin.discovered_resources
        assert len(plugin.discovered_tools) == 1
        assert len(plugin.discovered_resources) == 1

    def test_mcp_endpoints_work(self) -> "None":
        @get("/users", opt={"mcp_tool": "list_users"})
        async def get_users() -> "list[dict[str, Any]]":
            return [{"id": 1, "name": "Alice"}]

        app = Litestar(plugins=[LitestarMCP()], route_handlers=[get_users])
        with TestClient(app=app) as client:
            result = _rpc(client, "server/discover")
            assert "io.modelcontextprotocol/serverInfo" in result["result"]["_meta"]
            assert "capabilities" in result["result"]

            result = _rpc(client, "tools/list")
            assert len(result["result"]["tools"]) == 1
            assert result["result"]["tools"][0]["name"] == "list_users"

            result = _rpc(client, "resources/list")
            assert len(result["result"]["resources"]) == 1
            assert result["result"]["resources"][0]["name"] == "openapi"

    def test_openapi_resource_access(self) -> "None":
        app = Litestar(plugins=[LitestarMCP()])
        with TestClient(app=app) as client:
            result = _rpc(client, "resources/read", {"uri": "litestar://openapi"})
            contents = result["result"]["contents"]
            assert contents[0]["uri"] == "litestar://openapi"

    def test_default_openapi_schema_hides_plugin_routes_only(self) -> "None":
        @get("/users", mcp_tool="list_users")
        async def list_users() -> "list[dict[str, Any]]":
            return [{"id": 1, "name": "Alice"}]

        app = Litestar(
            route_handlers=[list_users],
            plugins=[LitestarMCP()],
            openapi_config=OpenAPIConfig(title="Test API", version="1.0.0"),
        )

        paths = _openapi_paths(app)

        assert "/users" in paths
        assert "/mcp" not in paths
        assert "/.well-known/oauth-protected-resource" not in paths
        assert "/.well-known/agent-card.json" not in paths
        assert "/.well-known/mcp-server.json" not in paths

    def test_openapi_schema_includes_plugin_routes_when_configured(self) -> "None":
        @get("/users", mcp_tool="list_users")
        async def list_users() -> "list[dict[str, Any]]":
            return [{"id": 1, "name": "Alice"}]

        app = Litestar(
            route_handlers=[list_users],
            plugins=[LitestarMCP(MCPConfig(include_in_schema=True))],
            openapi_config=OpenAPIConfig(title="Test API", version="1.0.0"),
        )

        paths = _openapi_paths(app)

        assert "/users" in paths
        assert "/mcp" in paths
        assert "/.well-known/oauth-protected-resource" not in paths
        assert "/.well-known/agent-card.json" not in paths
        assert "/.well-known/mcp-server.json" not in paths

    def test_route_opt_applies_to_mcp_router(self) -> "None":
        route_opt = {"auth_policy": "api-key"}

        app = Litestar(plugins=[LitestarMCP(MCPConfig(route_opt=route_opt))])

        assert all(opt["auth_policy"] == "api-key" for opt in _http_handler_opts(app, "/mcp"))
        assert route_opt == {"auth_policy": "api-key"}

    def test_default_mcp_router_has_no_auth_policy_opt(self) -> "None":
        app = Litestar(plugins=[LitestarMCP()])

        assert all("auth_policy" not in opt for opt in _http_handler_opts(app, "/mcp"))

    def test_tool_execution_real(self) -> "None":
        @post("/analyze", opt={"mcp_tool": "analyze_data"})
        async def analyze(data: "JSONBody[dict[str, Any]]") -> "dict[str, Any]":
            return {"result": "analyzed", "input": data}

        app = Litestar(plugins=[LitestarMCP()], route_handlers=[analyze])
        with TestClient(app=app) as client:
            test_data = {"test": "data", "count": 42}
            result = _rpc(client, "tools/call", {"name": "analyze_data", "arguments": test_data})
            content = result["result"]["content"]
            parsed = json.loads(content[0]["text"])
            assert parsed["result"] == "analyzed"
            assert parsed["input"] == test_data

    def test_error_handling(self) -> "None":
        app = Litestar(plugins=[LitestarMCP()])
        with TestClient(app=app) as client:
            result = _rpc(client, "resources/read", {"uri": "litestar://nonexistent"})
            assert "error" in result

            result = _rpc(client, "tools/call", {"name": "nonexistent", "arguments": {}})
            assert "error" in result

    def test_openapi_integration(self) -> "None":
        app = Litestar(plugins=[LitestarMCP()], openapi_config=OpenAPIConfig(title="My Custom API", version="2.1.0"))
        with TestClient(app=app) as client:
            result = _rpc(client, "server/discover")
            server_info = result["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
            assert server_info["name"] == "My Custom API"
            assert server_info["version"] == "2.1.0"

    def test_resource_exception_handling(self) -> "None":
        @get("/custom", opt={"mcp_resource": "custom_data"})
        async def custom_route() -> "dict[str, Any]":
            return {"custom": "data"}

        app = Litestar(plugins=[LitestarMCP()], route_handlers=[custom_route])
        with TestClient(app=app) as client:
            result = _rpc(client, "resources/read", {"uri": "litestar://custom_data"})
            contents = result["result"]["contents"]
            assert contents[0]["uri"] == "litestar://custom_data"

    def test_custom_resource_access(self) -> "None":
        @get("/custom", opt={"mcp_resource": "custom_data"})
        async def custom_route() -> "dict[str, Any]":
            return {"custom": "data", "timestamp": "2024-01-01", "version": "1.0"}

        app = Litestar(plugins=[LitestarMCP()], route_handlers=[custom_route])
        with TestClient(app=app) as client:
            result = _rpc(client, "resources/read", {"uri": "litestar://custom_data"})
            contents = result["result"]["contents"]
            assert contents[0]["uri"] == "litestar://custom_data"
            parsed = json.loads(contents[0]["text"])
            assert parsed["custom"] == "data"
            assert parsed["timestamp"] == "2024-01-01"
            assert parsed["version"] == "1.0"

    def test_nested_router_tool_discovery(self) -> "None":
        @get("/nested-tool", opt={"mcp_tool": "nested_tool"})
        async def nested_tool() -> "dict[str, Any]":
            return {"result": "nested"}

        router = Router(path="/nested", route_handlers=[nested_tool])
        plugin = LitestarMCP()
        app = Litestar(plugins=[plugin], route_handlers=[router])
        assert "nested_tool" in plugin.discovered_tools
        with TestClient(app=app) as client:
            listed = _rpc(client, "tools/list")
            assert any(tool["name"] == "nested_tool" for tool in listed["result"]["tools"])
            called = _rpc(client, "tools/call", {"name": "nested_tool", "arguments": {}})
            assert json.loads(called["result"]["content"][0]["text"]) == {"result": "nested"}

    def test_automatic_schema_generation(self) -> "None":
        @get("/users", opt={"mcp_tool": "list_users"})
        async def get_users(limit: "FromQuery[int]" = 10, active: "FromQuery[bool]" = True) -> "list[dict[str, Any]]":
            """Get users with pagination and filtering."""
            return [{"id": 1, "name": "Alice", "active": active}][:limit]

        app = Litestar(plugins=[LitestarMCP()], route_handlers=[get_users])
        with TestClient(app=app) as client:
            result = _rpc(client, "tools/list")
            tool = next(t for t in result["result"]["tools"] if t["name"] == "list_users")
            schema = tool["inputSchema"]
            assert schema["type"] == "object"
            assert "properties" in schema
            assert schema["properties"]["limit"]["type"] == "integer"
            assert schema["properties"]["active"]["type"] == "boolean"
            required = schema.get("required", [])
            assert "limit" not in required
            assert "active" not in required

    def test_decorator_based_discovery(self) -> "None":
        @get("/decorator-tool")
        @mcp_tool(name="decorator_tool")
        async def decorator_tool(message: "FromQuery[str]") -> "dict[str, str]":
            """A tool marked with decorator."""
            return {"message": f"Processed: {message}"}

        @get("/decorator-resource")
        @mcp_resource(name="decorator_resource")
        async def decorator_resource() -> "dict[str, Any]":
            """A resource marked with decorator."""
            return {"config": "value", "enabled": True}

        plugin = LitestarMCP()
        app = Litestar(plugins=[plugin], route_handlers=[decorator_tool, decorator_resource])

        assert "decorator_tool" in plugin.discovered_tools
        assert "decorator_resource" in plugin.discovered_resources

        with TestClient(app=app) as client:
            result = _rpc(client, "tools/call", {"name": "decorator_tool", "arguments": {"message": "test"}})
            parsed = json.loads(result["result"]["content"][0]["text"])
            assert parsed["message"] == "Processed: test"

            result = _rpc(client, "resources/read", {"uri": "litestar://decorator_resource"})
            contents = result["result"]["contents"]
            parsed = json.loads(contents[0]["text"])
            assert parsed["config"] == "value"
            assert parsed["enabled"] is True


@pytest.mark.parametrize("tool_outer", [True, False], ids=["tool_outer", "resource_outer"])
def test_stacked_tool_and_resource_route_discovers_both_roles(tool_outer: bool) -> None:
    tool_icons = [{"src": "https://example.com/tool.svg"}]
    res_icons = [{"src": "https://example.com/res.svg"}]
    tool_dec = mcp_tool(
        "calc",
        title="Calc Tool",
        icons=tool_icons,
        meta={"ui": {"resourceUri": "ui://calc/view.html"}},
    )
    res_dec = mcp_resource(
        "calc_ui",
        uri="ui://calc/view.html",
        mime_type="text/html;profile=mcp-app",
        title="Calc Resource",
        icons=res_icons,
        meta={"ui": {"prefersBorder": True}},
    )

    def raw_calc() -> str:
        return "<main>Calc</main>"

    decorated = tool_dec(res_dec(raw_calc)) if tool_outer else res_dec(tool_dec(raw_calc))
    route_handler = get("/calc", sync_to_thread=False)(decorated)

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[route_handler], plugins=[plugin])

    assert "calc" in plugin.discovered_tools
    assert "calc_ui" in plugin.discovered_resources
    handler = plugin.discovered_tools["calc"]
    assert plugin.discovered_resources["calc_ui"] is handler
    assert get_mcp_metadata(handler, kind="tool") == {
        "type": "tool",
        "name": "calc",
        "title": "Calc Tool",
        "icons": tool_icons,
        "meta": {"ui": {"resourceUri": "ui://calc/view.html"}},
    }
    assert get_mcp_metadata(handler, kind="resource") == {
        "type": "resource",
        "name": "calc_ui",
        "resource_uri": "ui://calc/view.html",
        "mime_type": "text/html;profile=mcp-app",
        "title": "Calc Resource",
        "icons": res_icons,
        "meta": {"ui": {"prefersBorder": True}},
    }

    with TestClient(app=app) as client:
        tools = _rpc(client, "tools/list")["result"]["tools"]
        resources = _rpc(client, "resources/list")["result"]["resources"]

    calc_tool = next(item for item in tools if item["name"] == "calc")
    calc_res = next(item for item in resources if item["name"] == "calc_ui")
    assert calc_tool["title"] == "Calc Tool"
    assert calc_tool["icons"] == tool_icons
    assert calc_tool["_meta"] == {"ui": {"resourceUri": "ui://calc/view.html"}}
    assert calc_res["title"] == "Calc Resource"
    assert calc_res["icons"] == res_icons
    assert calc_res["_meta"] == {"ui": {"prefersBorder": True}}


def test_register_tool_preserves_metadata_and_populates_descriptor_opts() -> None:
    def compute() -> dict[str, bool]:
        return {"ok": True}

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    icons = [{"src": "https://example.com/compute.svg"}]
    meta = {"ui": {"resourceUri": "ui://compute/app.html"}}
    custom_tool = Tool(
        compute,
        name="tt",
        description="Keep description",
        annotations={"readOnlyHint": True},
        output_schema=schema,
        title="TT",
        icons=icons,
        meta=meta,
    )

    plugin = LitestarMCP()
    plugin.register_tool(custom_tool)
    Litestar(plugins=[plugin])

    handler = plugin.discovered_tools["tt"]
    assert handler.opt["mcp_tool_title"] == "TT"
    assert handler.opt["mcp_tool_icons"] == icons
    assert handler.opt["mcp_tool_meta"] == meta

    fn_meta = get_mcp_metadata(get_handler_function(handler), kind="tool")
    assert fn_meta == {
        "type": "tool",
        "name": "tt",
        "description": "Keep description",
        "annotations": {"readOnlyHint": True},
        "output_schema": schema,
        "title": "TT",
        "icons": icons,
        "meta": meta,
    }


def test_skill_controller_descriptor_propagation_and_idempotent_rediscovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    icons = [{"src": "https://example.com/status.svg"}]

    class StatusSkills(SkillController):
        path = "/status-skills"

        @tool(name="status", title="Status Tool", icons=icons, meta={"role": "tool"})
        def status_tool(self) -> dict[str, str]:
            return {"state": "green"}

        @tool(name="override", title="Fallback Title", meta={"from": "tool"})
        def override_tool(self) -> dict[str, str]:
            return {"state": "custom"}

        @prompt(name="status", title="Status Prompt", meta={"role": "prompt"})
        async def status_prompt(self) -> str:
            return "Check service status"

    vars(StatusSkills)["_mcp_tool_override"].opt["mcp_tool_title"] = "Explicit Route Title"

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.registry"):
        plugin = LitestarMCP(MCPConfig(skill_controllers=[StatusSkills]))
        app = Litestar(plugins=[plugin])
        with TestClient(app=app) as client:
            tools_out = _rpc(client, "tools/list")["result"]["tools"]
            prompts_out = _rpc(client, "prompts/list")["result"]["prompts"]

    assert "Overwriting existing" not in caplog.text

    status_handler = plugin.discovered_tools["status"]
    assert status_handler.opt["mcp_tool_title"] == "Status Tool"
    assert status_handler.opt["mcp_tool_icons"] == icons
    assert status_handler.opt["mcp_tool_meta"] == {"role": "tool"}

    override_handler = plugin.discovered_tools["override"]
    assert override_handler.opt["mcp_tool_title"] == "Explicit Route Title"
    assert override_handler.opt["mcp_tool_meta"] == {"from": "tool"}

    prompt_reg = plugin.discovered_prompts["status"]
    assert prompt_reg.meta == {"role": "prompt"}
    assert prompt_reg.handler is not None
    assert "mcp_tool_title" not in prompt_reg.handler.opt
    assert "mcp_tool_icons" not in prompt_reg.handler.opt
    assert "mcp_tool_meta" not in prompt_reg.handler.opt

    tool_entry = next(item for item in tools_out if item["name"] == "status")
    prompt_entry = next(item for item in prompts_out if item["name"] == "status")
    assert tool_entry["title"] == "Status Tool"
    assert tool_entry["_meta"] == {"role": "tool"}
    assert prompt_entry["title"] == "Status Prompt"
    assert prompt_entry["_meta"] == {"role": "prompt"}


def test_receive_route_plugin_captures_app_and_ownership_layers_before_startup() -> None:
    class BootSkills(SkillController):
        path = "/boot-skills"
        prefix = "boot"

        @tool(name="ping_skill", title="Ping Skill")
        def ping_skill(self) -> str:
            return "pong"

        @prompt(name="guide", meta={"k": "v"})
        async def guide(self) -> str:
            return "Follow guide"

    @get("/hello", mcp_tool="hello", mcp_tool_title="Hello Tool", sync_to_thread=False)
    def hello() -> dict[str, str]:
        return {"hello": "world"}

    plugin = LitestarMCP(MCPConfig(skill_controllers=[BootSkills]))
    app = Litestar(route_handlers=[hello], plugins=[plugin])

    assert "hello" in plugin.discovered_tools
    assert "ping_skill" in plugin.discovered_tools
    assert "boot/guide" in plugin.discovered_prompts
    registered_handlers = {handler for route in app.routes for handler in getattr(route, "route_handlers", ())}
    assert plugin.discovered_tools["hello"] in registered_handlers
    assert plugin.discovered_tools["ping_skill"] in registered_handlers
    with TestClient(app=app) as client:
        tools = _rpc(client, "tools/list")["result"]["tools"]
        prompts = _rpc(client, "prompts/list")["result"]["prompts"]
    assert {"hello", "ping_skill"} <= {tool["name"] for tool in tools}
    assert any(prompt["name"] == "boot/guide" for prompt in prompts)


def test_post_startup_register_tool_mounts_live_and_rejects_conflicting_routes() -> None:
    """Verify plugin.register_tool works after Litestar startup and rejects duplicate (path, method) routes."""
    plugin = LitestarMCP()
    app = Litestar(plugins=[plugin])

    @tool(name="late_adder", description="Add numbers after startup.")
    def late_adder(a: int, b: int = 2) -> dict[str, int]:
        return {"sum": a + b}

    with TestClient(app=app) as client:
        plugin.register_tool(late_adder)
        tools = _rpc(client, "tools/list")["result"]["tools"]
        assert any(item["name"] == "late_adder" for item in tools)
        call_res = _rpc(client, "tools/call", {"name": "late_adder", "arguments": {"a": 5}})["result"]
        assert call_res["isError"] is False
        assert json.loads(call_res["content"][0]["text"]) == {"sum": 7}

        @post("/mcp/internal/tools/late_adder", mcp_tool="late_adder_dup", sync_to_thread=False)
        def conflicting_route() -> dict[str, str]:
            return {"bad": "dup"}

        with pytest.raises(ImproperlyConfiguredException, match="late_adder"):
            plugin.register_dynamic_handler(conflicting_route)


def test_plugin_rejects_mixed_decorator_uri_and_route_opt_template() -> None:
    """Verify mixing @mcp_resource(uri=...) and @get(mcp_resource_template=...) raises ValueError."""

    @mcp_resource("mixed_panel", uri="ui://panel/a")
    @get("/mixed/{slug:str}", mcp_resource_template="ui://panel/{slug}", sync_to_thread=False)
    def mixed_panel(slug: FromPath[str]) -> str:
        return slug

    with pytest.raises(ValueError, match="Cannot specify both 'uri' and 'uri_template'"):
        Litestar(route_handlers=[mixed_panel], plugins=[LitestarMCP()])


@pytest.mark.parametrize("disabled_value", [False, None, "", "   "])
def test_plugin_opt_false_none_or_blank_opts_out_of_registration(disabled_value: Any) -> None:
    """Verify setting mcp_tool/mcp_resource/mcp_prompt to False, None, or blank opts out cleanly."""

    @get(
        "/disabled",
        mcp_tool=disabled_value,
        mcp_resource=disabled_value,
        mcp_prompt=disabled_value,
        sync_to_thread=False,
    )
    def disabled_handler() -> dict[str, bool]:
        return {"ok": True}

    plugin = LitestarMCP()
    Litestar(route_handlers=[disabled_handler], plugins=[plugin])
    assert plugin.discovered_tools == {}
    assert plugin.discovered_resources == {}
    assert plugin.discovered_prompts == {}


def _mcp_handlers_by_name(app: "Litestar", path: "str" = "/mcp") -> "dict[str, Any]":
    route = next(route for route in app.routes if isinstance(route, HTTPRoute) and route.path == path)
    return {handler.name: handler for handler in route.route_handlers if handler.name}


def test_mcp_sse_handlers_declare_server_sent_event_return_type() -> None:
    """Verify mcp_get and mcp_jsonrpc resolve as ServerSentEvent for AsyncAPI discovery while keeping HTTP responses."""
    app = Litestar(plugins=[LitestarMCP()])
    handlers = _mcp_handlers_by_name(app)

    assert handlers["mcp_get"].parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True
    assert handlers["mcp_jsonrpc"].parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True

    with TestClient(app=app) as client:
        assert _rpc(client, "tools/list")["result"]["tools"] == []
        get_resp = client.get("/mcp")
        assert get_resp.status_code == 405


def test_mcp_asyncapi_metadata_omitted_when_asyncapi_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MCP routes do not attach AsyncAPI opt metadata when litestar-asyncapi is absent."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", False)
    app = Litestar(plugins=[LitestarMCP(MCPConfig(include_in_schema=True))])
    handlers = _mcp_handlers_by_name(app)

    assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_get"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_jsonrpc"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_delete"].opt


@pytest.mark.parametrize(
    ("include_in_schema", "enable_get_sse"),
    [
        (False, True),
        (True, True),
        (True, False),
    ],
)
def test_mcp_asyncapi_metadata_attachment_respects_include_in_schema(
    monkeypatch: pytest.MonkeyPatch,
    include_in_schema: bool,
    enable_get_sse: bool,
) -> None:
    """Verify MCPController attaches AsyncAPI metadata only when include_in_schema and GET SSE are enabled."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", True)
    monkeypatch.setattr(_typing, "AsyncAPIMetadata", _typing.AsyncAPIMetadataStub)
    monkeypatch.setattr(_typing, "AsyncAPIOperationDefinition", _typing.AsyncAPIOperationDefinitionStub)
    monkeypatch.setattr(_typing, "AsyncAPIMessageDefinition", _typing.AsyncAPIMessageDefinitionStub)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(include_in_schema=include_in_schema, enable_get_sse=enable_get_sse))])
    handlers = _mcp_handlers_by_name(app)

    assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_delete"].opt
    if not include_in_schema:
        assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_get"].opt
        assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_jsonrpc"].opt
        return

    post_meta = handlers["mcp_jsonrpc"].opt[_typing.ASYNCAPI_OPT_KEY]
    assert post_meta.operations["send"].operation_id is None
    if not enable_get_sse:
        assert _typing.ASYNCAPI_OPT_KEY not in handlers["mcp_get"].opt
        return

    get_meta = handlers["mcp_get"].opt[_typing.ASYNCAPI_OPT_KEY]
    assert get_meta.operations["send"].operation_id is None
    assert get_meta.operations["send"].title != post_meta.operations["send"].title


def test_mcp_asyncapi_metadata_preserves_user_route_opt_and_controller_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify user route_opt['asyncapi'] is preserved and shared MCPController class is never mutated."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", True)
    monkeypatch.setattr(_typing, "AsyncAPIMetadata", _typing.AsyncAPIMetadataStub)
    monkeypatch.setattr(_typing, "AsyncAPIOperationDefinition", _typing.AsyncAPIOperationDefinitionStub)
    monkeypatch.setattr(_typing, "AsyncAPIMessageDefinition", _typing.AsyncAPIMessageDefinitionStub)

    custom_meta = {"custom": "user-asyncapi"}
    custom_app = Litestar(
        plugins=[LitestarMCP(MCPConfig(include_in_schema=True, route_opt={_typing.ASYNCAPI_OPT_KEY: custom_meta}))]
    )
    custom_handlers = _mcp_handlers_by_name(custom_app)
    assert custom_handlers["mcp_get"].opt[_typing.ASYNCAPI_OPT_KEY] == custom_meta
    assert custom_handlers["mcp_jsonrpc"].opt[_typing.ASYNCAPI_OPT_KEY] == custom_meta

    included_app = Litestar(plugins=[LitestarMCP(MCPConfig(include_in_schema=True))])
    hidden_app = Litestar(plugins=[LitestarMCP(MCPConfig(include_in_schema=False))])

    assert _typing.ASYNCAPI_OPT_KEY in _mcp_handlers_by_name(included_app)["mcp_get"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in _mcp_handlers_by_name(hidden_app)["mcp_get"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in _mcp_handlers_by_name(hidden_app)["mcp_jsonrpc"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in MCPController.stream_events.opt
    assert _typing.ASYNCAPI_OPT_KEY not in MCPController.handle_jsonrpc.opt


@pytest.mark.asyncio
async def test_lifespan_shutdown_stops_running_task_and_open_stream() -> None:
    """Exiting app lifespan cancels in-flight MCP tasks and closes open subscription streams cleanly."""
    started = asyncio.Event()

    @get("/hang-tool", mcp_tool="hang_tool", opt={"mcp_task_support": "optional"})
    async def hang_tool() -> dict[str, bool]:
        started.set()
        await asyncio.sleep(60)
        return {"done": True}

    plugin = LitestarMCP(MCPConfig(tasks=True))
    app = Litestar(route_handlers=[hang_tool], plugins=[plugin])
    assert not any(getattr(fn, "__self__", None) is plugin for fn in app.on_startup)
    assert not any(getattr(fn, "__self__", None) is plugin for fn in app.on_shutdown)

    async with AsyncTestClient(app=app) as client:
        stream_id, stream = await plugin.registry.subscription_manager.open("listen", {"toolsListChanged": True})
        ack = await stream.__anext__()
        assert ack["method"] == "notifications/subscriptions/acknowledged"
        response = await mcp_post_async(
            client,
            "tools/call",
            {
                "name": "hang_tool",
                "arguments": {},
                "task": {},
                "_meta": {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
            },
            msg_id=1,
        )
        assert response.status_code == 200
        assert "taskId" in response.json()["result"]
        await asyncio.wait_for(started.wait(), timeout=2.0)

    assert plugin.registry.subscription_manager._streams.get(stream_id) is None
    assert plugin.task_store is not None
    assert not plugin.task_store._runners

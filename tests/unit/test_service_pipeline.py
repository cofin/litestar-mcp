"""Unit tests for MCPHandlerService pipeline wiring, LitestarMCP lifecycle, and MCP composition APIs."""

import json
import logging
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency  # noqa: TC002
from litestar.exceptions import NotAuthorizedException
from litestar.params import FromQuery
from litestar.testing import TestClient

from litestar_mcp import MCP, LitestarMCP, MCPConfig, MCPRequestStateConfig, MCPTaskConfig, confirm_tool_call
from litestar_mcp._compat import make_provider
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.mcp._network import URLPolicyError
from litestar_mcp.mcp.codemode import CodeMode
from litestar_mcp.mcp.providers import (
    VERSION_META_KEY,
    LocalProvider,
    ResourceDescriptor,
    ResourceTemplateDescriptor,
    ToolDescriptor,
)
from litestar_mcp.mcp.service import TASKS_EXTENSION, MCPHandlerService, MCPRequestContext
from litestar_mcp.mcp.tasks import MCPTaskRuntime, TaskRecord, ToolTaskCall
from litestar_mcp.mcp.transforms import Namespace, ToolTransform, VersionFilter, Visibility
from litestar_mcp.utils import get_handler_function, mcp_prompt, mcp_tool
from tests.conftest import NO_LOGGING_KWARGS
from tests.unit.conftest import mcp_post

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from litestar.connection import ASGIConnection
    from litestar.handlers import BaseRouteHandler

    from litestar_mcp.mcp.providers import PromptDescriptor


def _make_service(server: "MCP") -> "MCPHandlerService":
    app = server.app
    plugin = server.plugin
    return MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
        task_store=plugin.task_store,
        skill_catalog=plugin.skill_catalog,
    )


def _ctx(
    *,
    owner_id: "str | None" = None,
    meta: "dict[str, Any] | None" = None,
    client_capabilities: "dict[str, Any] | None" = None,
) -> "MCPRequestContext":
    return MCPRequestContext(
        client_id="unit-client",
        owner_id=owner_id,
        meta=MappingProxyType(meta) if meta is not None else None,
        client_capabilities=client_capabilities,
    )


class _FakeRemoteClient:
    """In-memory `RemoteMCPClient` returning deterministic responses for proxy tests."""

    def __init__(self) -> "None":
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        recorded = dict(params) if params is not None else {}
        self.calls.append((method, recorded))
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "tools/list": lambda _p: {
                "tools": [
                    {
                        "name": "ping",
                        "description": "Remote ping",
                        "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}},
                    }
                ]
            },
            "tools/call": lambda p: {
                "content": [{"type": "text", "text": f"remote:{p.get('arguments', {}).get('msg', '')}"}],
                "isError": False,
            },
            "resources/list": lambda _p: {
                "resources": [{"uri": "remote://status", "name": "status", "mimeType": "text/plain"}]
            },
            "resources/templates/list": lambda _p: {
                "resourceTemplates": [
                    {"uriTemplate": "remote://items/{item_id}", "name": "item", "mimeType": "text/plain"}
                ]
            },
            "resources/read": lambda p: {
                "contents": [{"uri": p["uri"], "mimeType": "text/plain", "text": f"read:{p['uri']}"}]
            },
            "prompts/list": lambda _p: {"prompts": [{"name": "hello", "description": "Remote hello"}]},
            "prompts/get": lambda p: {
                "messages": [{"role": "user", "content": {"type": "text", "text": f"prompt:{p['name']}"}}]
            },
        }
        if method not in handlers:
            msg = f"Unexpected method: {method}"
            raise AssertionError(msg)
        return handlers[method](recorded)


class _DuplicatePingProvider:
    """Custom provider exposing an un-namespaced `ping` tool to test duplicate precedence."""

    def __init__(self, label: "str" = "ext") -> "None":
        self._name = label

    @property
    def name(self) -> "str":
        return self._name

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        return [ToolDescriptor(name="ping", description="External ping", source_provider=self._name)]

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        return {"content": [{"type": "text", "text": f"from:{self._name}"}], "isError": False}

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        return ()

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        return ()

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        return ()

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))


class _ClosableProvider(_DuplicatePingProvider):
    """Custom provider recording `close()` invocations and optionally raising an error."""

    def __init__(self, label: "str", events: "list[str]", *, fail: "bool" = False) -> "None":
        super().__init__(label)
        self._events = events
        self._fail = fail

    async def close(self) -> "None":
        self._events.append(self._name)
        if self._fail:
            msg = f"boom:{self._name}"
            raise RuntimeError(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt"])
async def test_service_pipeline_visibility_enforced_directly_without_prior_list(kind: "str") -> "None":
    """Verify tag-based Visibility denies hidden primitives on direct calls with no prior list call."""
    server = MCP("vis-direct")

    @server.tool("public_tool", tags=["public"])
    def public_tool() -> "str":
        return "ok-tool"

    @server.tool("secret_tool", tags=["admin"])
    def secret_tool() -> "str":
        return "secret-tool"

    @server.resource("app://public", name="public_res", tags=["public"])
    def public_res() -> "str":
        return "ok-res"

    @server.resource("app://secret", name="secret_res", tags=["admin"])
    def secret_res() -> "str":
        return "secret-res"

    @server.resource("items://public/{item_id}", name="public_tpl", tags=["public"])
    def public_tpl(item_id: "str") -> "str":
        return f"pub:{item_id}"

    @server.resource("items://secret/{item_id}", name="secret_tpl", tags=["admin"])
    def secret_tpl(item_id: "str") -> "str":
        return f"sec:{item_id}"

    @server.prompt("public_prompt", tags=["public"])
    def public_prompt() -> "str":
        return "ok-prompt"

    @server.prompt("secret_prompt", tags=["admin"])
    def secret_prompt() -> "str":
        return "secret-prompt"

    server.add_transform(Visibility.allow(tags=["public"]))
    service = _make_service(server)
    ctx = _ctx()

    if kind == "tool":
        allowed = await service.tools_call({"name": "public_tool", "arguments": {}}, ctx)
        assert allowed["content"][0]["text"] == "ok-tool"
        with pytest.raises(JSONRPCErrorException) as exc_info:
            await service.tools_call({"name": "secret_tool", "arguments": {}}, ctx)
        assert exc_info.value.error.code == INVALID_PARAMS
    elif kind == "resource":
        allowed = await service.resources_read({"uri": "app://public"}, ctx)
        assert allowed["contents"][0]["text"] == "ok-res"
        with pytest.raises(JSONRPCErrorException) as exc_info:
            await service.resources_read({"uri": "app://secret"}, ctx)
        assert exc_info.value.error.code == INVALID_PARAMS
    elif kind == "template":
        allowed = await service.resources_read({"uri": "items://public/42"}, ctx)
        assert allowed["contents"][0]["text"] == "pub:42"
        with pytest.raises(JSONRPCErrorException) as exc_info:
            await service.resources_read({"uri": "items://secret/42"}, ctx)
        assert exc_info.value.error.code == INVALID_PARAMS
    else:
        allowed = await service.prompts_get({"name": "public_prompt", "arguments": {}}, ctx)
        assert allowed["messages"][0]["content"]["text"] == "ok-prompt"
        with pytest.raises(JSONRPCErrorException) as exc_info:
            await service.prompts_get({"name": "secret_prompt", "arguments": {}}, ctx)
        assert exc_info.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_service_pipeline_per_request_visibility_evaluates_fresh_without_bleed() -> "None":
    """Verify request-scoped PipelineCatalog re-evaluates Visibility predicates per caller context."""
    server = MCP("tenant-vis")

    @server.tool("alpha_tool", tags=["tenant:alpha"])
    def alpha_tool() -> "str":
        return "alpha"

    @server.tool("beta_tool", tags=["tenant:beta"])
    def beta_tool() -> "str":
        return "beta"

    def tenant_predicate(_kind: "str", desc: "Any", ctx: "MCPRequestContext | None") -> "bool":
        tenant = ctx.owner_id if ctx is not None else None
        return tenant is not None and f"tenant:{tenant}" in getattr(desc, "tags", ())

    server.add_transform(Visibility(tenant_predicate))
    service = _make_service(server)

    alpha_ctx = _ctx(owner_id="alpha")
    beta_ctx = _ctx(owner_id="beta")

    alpha_res = await service.tools_call({"name": "alpha_tool", "arguments": {}}, alpha_ctx)
    assert alpha_res["content"][0]["text"] == "alpha"
    with pytest.raises(JSONRPCErrorException) as alpha_denied:
        await service.tools_call({"name": "beta_tool", "arguments": {}}, alpha_ctx)
    assert alpha_denied.value.error.code == INVALID_PARAMS

    beta_res = await service.tools_call({"name": "beta_tool", "arguments": {}}, beta_ctx)
    assert beta_res["content"][0]["text"] == "beta"
    with pytest.raises(JSONRPCErrorException) as beta_denied:
        await service.tools_call({"name": "alpha_tool", "arguments": {}}, beta_ctx)
    assert beta_denied.value.error.code == INVALID_PARAMS


def _build_multi_version_server(deduplicate: "str") -> "MCP":
    server = MCP("versioned-server")

    @server.tool("calc", version="1.0.0")
    def calc_v1(x: "int") -> "str":
        return f"v1:{x}"

    @server.tool("calc", version="2.0.0")
    def calc_v2(x: "int") -> "str":
        return f"v2:{x}"

    @server.resource("app://doc", name="doc", version="1.0.0")
    def doc_v1() -> "str":
        return "doc-v1"

    @server.resource("app://doc", name="doc", version="2.0.0")
    def doc_v2() -> "str":
        return "doc-v2"

    @server.resource("users://{user_id}", name="user_profile", version="1.0.0")
    def user_v1(user_id: "str") -> "str":
        return f"user-v1:{user_id}"

    @server.resource("users://{user_id}", name="user_profile", version="2.0.0")
    def user_v2(user_id: "str") -> "str":
        return f"user-v2:{user_id}"

    @server.prompt("greet", version="1.0.0")
    def greet_v1(who: "str") -> "str":
        return f"hello-v1:{who}"

    @server.prompt("greet", version="2.0.0")
    def greet_v2(who: "str") -> "str":
        return f"hello-v2:{who}"

    server.add_transform(VersionFilter(deduplicate=cast("Any", deduplicate)))
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("deduplicate", ["highest", "all"])
@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt"])
async def test_service_pipeline_version_filter_direct_dispatch(
    deduplicate: "str",
    kind: "str",
) -> "None":
    """Verify VersionFilter deduplicate modes and direct params._meta version selection with no prior list."""
    service = _make_service(_build_multi_version_server(deduplicate))
    ctx = _ctx()

    if kind == "tool":
        default_res = await service.tools_call({"name": "calc", "arguments": {"x": 5}}, ctx)
        assert default_res["content"][0]["text"] == "v2:5"
        v1_params = {"name": "calc", "arguments": {"x": 5}, "_meta": {VERSION_META_KEY: "1.0.0"}}
        if deduplicate == "all":
            v1_res = await service.tools_call(v1_params, ctx)
            assert v1_res["content"][0]["text"] == "v1:5"
        else:
            with pytest.raises(JSONRPCErrorException) as exc_info:
                await service.tools_call(v1_params, ctx)
            assert exc_info.value.error.code == INVALID_PARAMS
        with pytest.raises(JSONRPCErrorException) as missing_exc:
            await service.tools_call(
                {"name": "calc", "arguments": {"x": 5}, "_meta": {VERSION_META_KEY: "9.9.9"}},
                ctx,
            )
        assert missing_exc.value.error.code == INVALID_PARAMS
    elif kind == "resource":
        default_res = await service.resources_read({"uri": "app://doc"}, ctx)
        assert default_res["contents"][0]["text"] == "doc-v2"
        v1_params = {"uri": "app://doc", "_meta": {VERSION_META_KEY: "1.0.0"}}
        if deduplicate == "all":
            v1_res = await service.resources_read(v1_params, ctx)
            assert v1_res["contents"][0]["text"] == "doc-v1"
        else:
            with pytest.raises(JSONRPCErrorException) as exc_info:
                await service.resources_read(v1_params, ctx)
            assert exc_info.value.error.code == INVALID_PARAMS
    elif kind == "template":
        default_res = await service.resources_read({"uri": "users://alice"}, ctx)
        assert default_res["contents"][0]["text"] == "user-v2:alice"
        v1_params = {"uri": "users://alice", "_meta": {VERSION_META_KEY: "1.0.0"}}
        if deduplicate == "all":
            v1_res = await service.resources_read(v1_params, ctx)
            assert v1_res["contents"][0]["text"] == "user-v1:alice"
        else:
            with pytest.raises(JSONRPCErrorException) as exc_info:
                await service.resources_read(v1_params, ctx)
            assert exc_info.value.error.code == INVALID_PARAMS
    else:
        default_res = await service.prompts_get({"name": "greet", "arguments": {"who": "Bob"}}, ctx)
        assert default_res["messages"][0]["content"]["text"] == "hello-v2:Bob"
        v1_params = {"name": "greet", "arguments": {"who": "Bob"}, "_meta": {VERSION_META_KEY: "1.0.0"}}
        if deduplicate == "all":
            v1_res = await service.prompts_get(v1_params, ctx)
            assert v1_res["messages"][0]["content"]["text"] == "hello-v1:Bob"
        else:
            with pytest.raises(JSONRPCErrorException) as exc_info:
                await service.prompts_get(v1_params, ctx)
            assert exc_info.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt"])
async def test_service_pipeline_exact_unversioned_dispatch_never_falls_back(kind: "str") -> "None":
    """Verify selecting unversioned `(name, None)` with `exact_version=True` never falls back to `2.0.0`."""
    server = MCP("unversioned-exact")

    @server.tool("op")
    def op_unversioned() -> "str":
        return "tool-unversioned"

    @server.tool("op", version="2.0.0")
    def op_v2() -> "str":
        return "tool-v2"

    @server.resource("app://item", name="item")
    def item_unversioned() -> "str":
        return "res-unversioned"

    @server.resource("app://item", name="item", version="2.0.0")
    def item_v2() -> "str":
        return "res-v2"

    @server.resource("tpl://{slug}", name="tpl")
    def tpl_unversioned(slug: "str") -> "str":
        return f"tpl-unversioned:{slug}"

    @server.resource("tpl://{slug}", name="tpl", version="2.0.0")
    def tpl_v2(slug: "str") -> "str":
        return f"tpl-v2:{slug}"

    @server.prompt("note")
    def note_unversioned() -> "str":
        return "prompt-unversioned"

    @server.prompt("note", version="2.0.0")
    def note_v2() -> "str":
        return "prompt-v2"

    server.add_transform(VersionFilter(max_version="1.0.0", include_unversioned=True))
    service = _make_service(server)
    ctx = _ctx()

    if kind == "tool":
        res = await service.tools_call({"name": "op", "arguments": {}}, ctx)
        assert res["content"][0]["text"] == "tool-unversioned"
    elif kind == "resource":
        res = await service.resources_read({"uri": "app://item"}, ctx)
        assert res["contents"][0]["text"] == "res-unversioned"
    elif kind == "template":
        res = await service.resources_read({"uri": "tpl://abc"}, ctx)
        assert res["contents"][0]["text"] == "tpl-unversioned:abc"
    else:
        res = await service.prompts_get({"name": "note", "arguments": {}}, ctx)
        assert res["messages"][0]["content"]["text"] == "prompt-unversioned"

    local_only_v2 = MCP("only-v2")

    @local_only_v2.tool("only", version="2.0.0")
    def only_v2() -> "str":
        return "v2"

    @local_only_v2.resource("only://doc", name="only_doc", version="2.0.0")
    def only_doc_v2() -> "str":
        return "v2"

    @local_only_v2.prompt("only_prompt", version="2.0.0")
    def only_prompt_v2() -> "str":
        return "v2"

    v2_service = _make_service(local_only_v2)
    local_provider = v2_service._build_local_provider()
    with pytest.raises(JSONRPCErrorException) as tool_err:
        await local_provider.call_tool("only", {}, ctx, version=None, exact_version=True)
    assert tool_err.value.error.code == INVALID_PARAMS
    with pytest.raises(JSONRPCErrorException) as res_err:
        await local_provider.read_resource("only://doc", ctx, version=None, exact_version=True)
    assert res_err.value.error.code == INVALID_PARAMS
    with pytest.raises(JSONRPCErrorException) as prompt_err:
        await local_provider.get_prompt("only_prompt", {}, ctx, version=None, exact_version=True)
    assert prompt_err.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_version", ["", "   ", 123, ["1.0.0"]])
async def test_service_pipeline_rejects_invalid_version_meta_without_filter(bad_version: "Any") -> "None":
    """Verify terminal dispatcher rejects non-string or blank VERSION_META_KEY with INVALID_PARAMS."""
    server = MCP("bad-ver")

    @server.tool("search", version="1.0.0")
    def search_v1() -> "str":
        return "v1"

    service = _make_service(server)
    with pytest.raises(JSONRPCErrorException) as exc_info:
        await service.tools_call({"name": "search", "arguments": {}, "_meta": {VERSION_META_KEY: bad_version}}, _ctx())
    assert exc_info.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_service_pipeline_codemode_direct_invocation_without_prior_list() -> "None":
    """Verify CodeMode search_tools, get_tool_schema, and execute_code work directly with no prior list call."""
    server = MCP("codemode-server")

    @server.tool("add", tags=["public", "math"], version="1.0.0")
    def add_v1(x: "int", y: "int") -> "dict[str, int]":
        """Add two numbers (legacy)."""
        return {"sum": x + y - 1}

    @server.tool("add", tags=["public", "math"], version="2.0.0")
    def add_v2(x: "int", y: "int") -> "dict[str, int]":
        """Add two integers accurately."""
        return {"sum": x + y}

    @server.tool("multiply", tags=["public", "math"])
    def multiply(x: "int", y: "int") -> "dict[str, int]":
        """Multiply two integers."""
        return {"product": x * y}

    @server.tool("secret_reset", tags=["admin"])
    def secret_reset() -> "str":
        """Admin-only reset."""
        return "reset"

    server.add_transform(Visibility.allow(tags=["public"]))
    server.add_transform(VersionFilter(deduplicate="highest"))
    server.add_transform(CodeMode())

    service = _make_service(server)
    ctx = _ctx()

    search_out = await service.tools_call({"name": "search_tools", "arguments": {"query": "add"}}, ctx)
    found_tools = search_out["structuredContent"]["tools"]
    assert [(item["name"], item["version"]) for item in found_tools] == [("add", "2.0.0")]

    schema_out = await service.tools_call(
        {"name": "get_tool_schema", "arguments": {"names": ["add", "secret_reset"]}},
        ctx,
    )
    assert "add" in schema_out["structuredContent"]["schemas"]
    assert schema_out["structuredContent"]["missing"] == ["secret_reset"]

    exec_out = await service.tools_call(
        {
            "name": "execute_code",
            "arguments": {
                "code": (
                    'a = await call_tool("add", {"x": 2, "y": 3})\n'
                    'b = await call_tool("multiply", {"x": a["structuredContent"]["sum"], "y": 4})\n'
                    'result = b["structuredContent"]["product"]'
                )
            },
        },
        ctx,
    )
    assert exec_out["isError"] is False
    assert exec_out["structuredContent"]["result"] == 20

    with pytest.raises(JSONRPCErrorException) as hidden_call:
        await service.tools_call({"name": "add", "arguments": {"x": 1, "y": 2}}, ctx)
    assert hidden_call.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_mounted_server_provider_preserves_all_tools_and_tags_beyond_page_size() -> "None":
    """Verify MountedServerProvider collects unpaginated child descriptors preserving tags for parent Visibility."""
    child = MCP("child", config=MCPConfig(list_page_size=2))

    def _register_tagged_tool(tool_name: "str", tag: "str") -> "None":
        @child.tool(tool_name, tags=[tag])
        def _fn() -> "str":
            return tool_name

    _register_tagged_tool("pub_1", "public")
    _register_tagged_tool("pub_2", "public")
    _register_tagged_tool("pub_3", "public")
    _register_tagged_tool("pub_4", "public")
    _register_tagged_tool("priv_1", "internal")
    _register_tagged_tool("priv_2", "internal")
    _register_tagged_tool("priv_3", "internal")

    parent = MCP("parent", config=MCPConfig(list_page_size=20))
    child_app_was_none = child._app is None
    parent_app_was_none = parent._app is None
    assert child_app_was_none is True
    assert parent_app_was_none is True

    parent.mount(child, namespace="sub")
    parent.add_transform(Visibility.allow(tags=["public"]))

    child_still_uninitialized = child._app is None
    assert child_still_uninitialized is True

    parent_routes = [route.path for route in parent.app.routes]
    assert not any("/internal/tools/pub_" in path for path in parent_routes)

    service = _make_service(parent)
    listed = await service.tools_list({}, _ctx())
    listed_names = [entry["name"] for entry in listed["tools"]]
    assert listed_names == ["sub_pub_1", "sub_pub_2", "sub_pub_3", "sub_pub_4"]

    called = await service.tools_call({"name": "sub_pub_4", "arguments": {}}, _ctx())
    assert called["content"][0]["text"] == "pub_4"

    with pytest.raises(JSONRPCErrorException) as denied:
        await service.tools_call({"name": "sub_priv_1", "arguments": {}}, _ctx())
    assert denied.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_local_provider_preserves_di_guards_hooks_mrtr_and_tasks() -> "None":
    """Verify local route handlers keep DI, guards, hooks, MRTR request state, and tasks in a transformed pipeline."""
    hook_events: list[str] = []

    def provide_factor() -> "int":
        return 10

    def require_header_guard(connection: "ASGIConnection[Any, Any, Any, Any]", _: "BaseRouteHandler") -> "None":
        if connection.headers.get("x-allow") != "yes":
            msg = "missing x-allow"
            raise NotAuthorizedException(msg)

    def before_hook(tool_name: "str", _args: "dict[str, Any]", _req: "Any") -> "None":
        hook_events.append(f"before:{tool_name}")

    def after_hook(
        tool_name: "str",
        _args: "dict[str, Any]",
        _req: "Any",
        *,
        result: "Any",
        exception: "Exception | None",
        duration: "float",
    ) -> "None":
        assert duration >= 0.0
        hook_events.append(f"after:{tool_name}:{exception is None}:{result is not None}")

    @get(
        "/compute",
        mcp_tool="compute",
        guards=[require_header_guard],
        dependencies={"factor": make_provider(provide_factor, key="factor", scope="handler", sync_to_thread=False)},
        sync_to_thread=False,
    )
    def compute(value: FromQuery[int], factor: "NamedDependency[int]") -> "dict[str, int]":
        return {"answer": value * factor}

    @get("/confirm-op", mcp_tool="confirm_op", sync_to_thread=False)
    def confirm_op(target: FromQuery[str], mcp_context: "NamedDependency[MCPRequestContext]") -> "Any":
        pending = confirm_tool_call(f"Confirm {target}?", confirmation_id="do-op", context=mcp_context)
        if pending is not None:
            return pending
        return {"confirmed": target}

    @get("/slow-op", mcp_tool="slow_op", mcp_task="optional", sync_to_thread=False)
    def slow_op() -> "dict[str, bool]":
        return {"done": True}

    config = MCPConfig(
        before_tool_call=before_hook,
        after_tool_call=after_hook,
        tool_request_state=MCPRequestStateConfig(
            secret=b"test-token-placeholder-secret-32b",
            owner_key=lambda ctx: ctx.client_id,
        ),
        tasks=MCPTaskConfig(executor="in_process"),
        transforms=[
            ToolTransform("compute", name="scaled_compute"),
            Namespace("ops"),
        ],
    )
    plugin = LitestarMCP(config=config)
    app = Litestar(route_handlers=[compute, confirm_op, slow_op], plugins=[plugin])

    with TestClient(app=app) as client:
        denied_resp = mcp_post(
            client,
            "tools/call",
            {"name": "ops_scaled_compute", "arguments": {"value": 3}},
            msg_id=1,
        ).json()
        assert denied_resp["result"]["isError"] is True

        allowed_resp = mcp_post(
            client,
            "tools/call",
            {"name": "ops_scaled_compute", "arguments": {"value": 3}},
            msg_id=2,
            headers={"x-allow": "yes"},
        ).json()
        assert allowed_resp["result"]["isError"] is False
        assert json.loads(allowed_resp["result"]["content"][0]["text"]) == {"answer": 30}
        assert "before:compute" in hook_events
        assert "after:compute:True:True" in hook_events

        mrtr_meta: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
        first_round = mcp_post(
            client,
            "tools/call",
            {"name": "ops_confirm_op", "arguments": {"target": "db"}, "_meta": mrtr_meta},
            msg_id=3,
        ).json()
        assert first_round["result"]["resultType"] == "input_required"
        request_state = first_round["result"]["requestState"]

        second_round = mcp_post(
            client,
            "tools/call",
            {
                "name": "ops_confirm_op",
                "arguments": {"target": "db"},
                "requestState": request_state,
                "inputResponses": {"confirmation": {"action": "accept", "content": {"confirm": True}}},
                "_meta": mrtr_meta,
            },
            msg_id=4,
        ).json()
        assert json.loads(second_round["result"]["content"][0]["text"]) == {"confirmed": "db"}

        task_meta: dict[str, Any] = {
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}
        }
        task_resp = mcp_post(
            client,
            "tools/call",
            {"name": "ops_slow_op", "arguments": {}, "_meta": task_meta},
            msg_id=5,
        ).json()
        assert task_resp["result"]["resultType"] == "task"


@pytest.mark.asyncio
async def test_duplicate_provider_tool_precedence_warns_and_local_wins(
    caplog: "pytest.LogCaptureFixture",
) -> "None":
    """Verify local provider wins duplicate un-namespaced tool names and logs a warning."""
    server = MCP("dup-check", logging_config=None)

    @server.tool("ping")
    def local_ping() -> "str":
        return "from:local"

    server.add_provider(_DuplicatePingProvider("ext"))
    service = _make_service(server)

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.service"):
        listed = await service.tools_list({}, _ctx())
    assert [tool["name"] for tool in listed["tools"]] == ["ping"]
    assert "Duplicate tool 'ping'" in caplog.text

    called = await service.tools_call({"name": "ping", "arguments": {}}, _ctx())
    assert called["content"][0]["text"] == "from:local"


@pytest.mark.asyncio
async def test_server_capabilities_advertises_prompts_when_external_provider_registered() -> "None":
    """Verify _server_capabilities advertises prompts when external providers are registered."""
    server = MCP("cap-check")
    before_service = _make_service(server)
    before_discover = await before_service.server_discover({}, _ctx())
    assert "prompts" not in before_discover["capabilities"]

    server.add_provider(LocalProvider(name="ext"))
    after_service = _make_service(server)
    after_discover = await after_service.server_discover({}, _ctx())
    assert after_discover["capabilities"]["prompts"] == {"listChanged": True}


@pytest.mark.asyncio
async def test_mcp_multi_version_decorators_and_litestar_mcp_prompts() -> "None":
    """Verify multi-version @mcp decorators, LitestarMCP(prompts=...) versions, and opt precedence."""
    server = MCP("multi-ver")

    @server.tool("search", version="1.0.0")
    def search_v1(q: "str") -> "str":
        return f"v1:{q}"

    @server.tool("search", version="2.0.0")
    def search_v2(q: "str") -> "str":
        return f"v2:{q}"

    @server.resource("users://{user_id}", name="user", version="1.0.0")
    def user_v1(user_id: "str") -> "str":
        return f"u1:{user_id}"

    @server.resource("users://{user_id}", name="user", version="2.0.0")
    def user_v2(user_id: "str") -> "str":
        return f"u2:{user_id}"

    @server.prompt("summary", version="1.0.0")
    def summary_v1(topic: "str") -> "str":
        return f"s1:{topic}"

    @server.prompt("summary", version="2.0.0")
    def summary_v2(topic: "str") -> "str":
        return f"s2:{topic}"

    service = _make_service(server)
    ctx = _ctx()

    t1 = await service.tools_call(
        {"name": "search", "arguments": {"q": "a"}, "_meta": {VERSION_META_KEY: "1.0.0"}}, ctx
    )
    t2 = await service.tools_call(
        {"name": "search", "arguments": {"q": "a"}, "_meta": {VERSION_META_KEY: "2.0.0"}}, ctx
    )
    assert t1["content"][0]["text"] == "v1:a"
    assert t2["content"][0]["text"] == "v2:a"

    r1 = await service.resources_read({"uri": "users://7", "_meta": {VERSION_META_KEY: "1.0.0"}}, ctx)
    r2 = await service.resources_read({"uri": "users://7", "_meta": {VERSION_META_KEY: "2.0.0"}}, ctx)
    assert r1["contents"][0]["text"] == "u1:7"
    assert r2["contents"][0]["text"] == "u2:7"

    p1 = await service.prompts_get(
        {"name": "summary", "arguments": {"topic": "mcp"}, "_meta": {VERSION_META_KEY: "1.0.0"}}, ctx
    )
    p2 = await service.prompts_get(
        {"name": "summary", "arguments": {"topic": "mcp"}, "_meta": {VERSION_META_KEY: "2.0.0"}}, ctx
    )
    assert p1["messages"][0]["content"]["text"] == "s1:mcp"
    assert p2["messages"][0]["content"]["text"] == "s2:mcp"

    @mcp_prompt("welcome", version="1.0.0")
    def welcome_v1(user: "str") -> "str":
        return f"welcome-v1:{user}"

    @mcp_prompt("welcome", version="2.0.0")
    def welcome_v2(user: "str") -> "str":
        return f"welcome-v2:{user}"

    @mcp_tool("precedence_tool", version="1.0.0")
    @get(
        "/precedence-tool",
        mcp_version="2.0.0",
        mcp_tool_version="3.0.0",
        sync_to_thread=False,
    )
    def precedence_handler() -> "str":
        return "ok"

    @get("/shared-ver", mcp_tool="shared_tool", mcp_version="1.5.0", sync_to_thread=False)
    def shared_ver_handler() -> "str":
        return "shared"

    plugin = LitestarMCP(prompts=[welcome_v1, welcome_v2])
    app = Litestar(route_handlers=[precedence_handler, shared_ver_handler], plugins=[plugin])
    assert ("welcome", "1.0.0") in plugin.registry.versioned_prompts
    assert ("welcome", "2.0.0") in plugin.registry.versioned_prompts
    assert ("precedence_tool", "3.0.0") in plugin.registry.versioned_tools
    assert ("shared_tool", "1.5.0") in plugin.registry.versioned_tools

    plugin_service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
    )
    w1 = await plugin_service.prompts_get(
        {"name": "welcome", "arguments": {"user": "Ada"}, "_meta": {VERSION_META_KEY: "1.0.0"}},
        ctx,
    )
    w2 = await plugin_service.prompts_get(
        {"name": "welcome", "arguments": {"user": "Ada"}, "_meta": {VERSION_META_KEY: "2.0.0"}},
        ctx,
    )
    assert w1["messages"][0]["content"]["text"] == "welcome-v1:Ada"
    assert w2["messages"][0]["content"]["text"] == "welcome-v2:Ada"


@pytest.mark.parametrize("bad_version", ["", "   ", 42])
def test_mcp_decorators_reject_invalid_version(bad_version: "Any") -> "None":
    """Verify @mcp.tool, @mcp.resource, and @mcp.prompt validate version strings eagerly."""
    server = MCP("invalid-ver")
    expected_exc = ValueError if isinstance(bad_version, str) else TypeError

    with pytest.raises(expected_exc, match="version must be a non-empty string"):
        server.tool("bad_t", version=bad_version)
    with pytest.raises(expected_exc, match="version must be a non-empty string"):
        server.resource("app://bad", name="bad_r", version=bad_version)
    with pytest.raises(expected_exc, match="version must be a non-empty string"):
        server.prompt("bad_p", version=bad_version)


def test_plugin_on_startup_validates_all_versioned_tool_header_schemas() -> "None":
    """Verify on_startup validates header schemas for every registered version, not just the highest."""

    @mcp_tool(
        "hdr_tool",
        version="1.0.0",
        input_schema={"type": "object", "properties": {"val": {"type": "string", "x-mcp-header": "bad header"}}},
    )
    @get("/h-v1", sync_to_thread=False)
    def hdr_v1(val: FromQuery[str]) -> "str":
        return val

    @mcp_tool("hdr_tool", version="2.0.0")
    @get("/h-v2", sync_to_thread=False)
    def hdr_v2(ok: FromQuery[str]) -> "str":
        return ok

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[hdr_v1, hdr_v2], plugins=[plugin], **NO_LOGGING_KWARGS)
    assert get_handler_function(plugin.registry.tools["hdr_tool"]) is get_handler_function(hdr_v2)
    with pytest.raises(ValueError, match="x-mcp-header"):
        plugin.on_startup(app)


@pytest.mark.asyncio
async def test_mcp_mount_self_mount_rejection_and_transform_order() -> "None":
    """Verify self-mounting raises ValueError and mount applies transforms before Namespace."""
    parent = MCP("parent")
    with pytest.raises(ValueError, match="Cannot mount"):
        parent.mount(parent)
    with pytest.raises(ValueError, match="Cannot mount"):
        parent.mount(parent.plugin)
    with pytest.raises(ValueError, match="Cannot mount"):
        parent.plugin.mount(parent)
    with pytest.raises(ValueError, match="Cannot mount"):
        parent.plugin.mount(parent.plugin)
    with pytest.raises(TypeError, match="Transform"):
        parent.mount(MCP("other"), transforms=[cast("Any", object())])

    child = MCP("child")

    @child.tool("raw_add")
    def raw_add(a: "int", b: "int") -> "int":
        return a + b

    parent.mount(child, namespace="math", transforms=[ToolTransform("raw_add", name="sum")])
    service = _make_service(parent)
    listed = await service.tools_list({}, _ctx())
    assert [tool["name"] for tool in listed["tools"]] == ["math_sum"]
    called = await service.tools_call({"name": "math_sum", "arguments": {"a": 4, "b": 6}}, _ctx())
    assert json.loads(called["content"][0]["text"]) == 10


@pytest.mark.asyncio
async def test_mcp_from_openapi_and_as_proxy_classmethods() -> "None":
    """Verify MCP.from_openapi and MCP.as_proxy construct working composed MCP servers."""
    openapi_spec: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "Pets API", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {
            "/pets/{pet_id}": {
                "get": {
                    "operationId": "get_pet",
                    "summary": "Fetch a pet",
                    "parameters": [{"name": "pet_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }

    def _mock_openapi(request: "httpx2.Request") -> "httpx2.Response":
        assert str(request.url) == "https://api.example.com/pets/fido"
        return httpx2.Response(200, json={"id": "fido", "species": "dog"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_mock_openapi)) as mock_client:
        openapi_server = MCP.from_openapi(
            openapi_spec,
            allowed_hosts=["api.example.com"],
            client=mock_client,
        )
        assert openapi_server.config.name == "Pets API"
        oa_service = _make_service(openapi_server)
        oa_tools = await oa_service.tools_list({}, _ctx())
        assert [t["name"] for t in oa_tools["tools"]] == ["get_pet"]
        oa_call = await oa_service.tools_call({"name": "get_pet", "arguments": {"pet_id": "fido"}}, _ctx())
        assert oa_call["isError"] is False
        assert oa_call["structuredContent"] == {"id": "fido", "species": "dog"}

    remote = _FakeRemoteClient()
    proxy_server = MCP.as_proxy(remote, name="proxy-srv", namespace="ext")
    assert proxy_server.config.name == "proxy-srv"
    proxy_service = _make_service(proxy_server)
    proxy_tools = await proxy_service.tools_list({}, _ctx())
    assert [t["name"] for t in proxy_tools["tools"]] == ["ext_ping"]
    proxy_call = await proxy_service.tools_call({"name": "ext_ping", "arguments": {"msg": "hi"}}, _ctx())
    assert proxy_call["content"][0]["text"] == "remote:hi"
    proxy_read = await proxy_service.resources_read({"uri": "remote://ext/status"}, _ctx())
    assert proxy_read["contents"][0]["text"] == "read:remote://status"
    proxy_prompt = await proxy_service.prompts_get({"name": "ext_hello", "arguments": {}}, _ctx())
    assert proxy_prompt["messages"][0]["content"]["text"] == "prompt:hello"

    with pytest.raises(URLPolicyError):
        MCP.as_proxy("http://127.0.0.1/mcp")


def test_plugin_on_shutdown_closes_providers_and_suppresses_errors(
    caplog: "pytest.LogCaptureFixture",
) -> "None":
    """Verify LitestarMCP.on_shutdown closes every closable provider even when an earlier close raises."""
    close_events: list[str] = []
    config = MCPConfig(
        providers=[
            _ClosableProvider("failing", close_events, fail=True),
            _DuplicatePingProvider("no_close"),
            _ClosableProvider("healthy", close_events, fail=False),
        ]
    )
    plugin = LitestarMCP(config=config)
    assert len(plugin.registry.providers) == 3

    app = Litestar(plugins=[plugin], **NO_LOGGING_KWARGS)
    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.plugin"), TestClient(app=app):
        pass

    assert close_events == ["failing", "healthy"]
    assert "Failed to close MCP provider 'failing'" in caplog.text


@pytest.mark.parametrize("request_kind", ["tools_list", "malformed_body"])
def test_plugin_on_shutdown_runs_once_per_lifespan_after_mcp_post(
    request_kind: "str",
    caplog: "pytest.LogCaptureFixture",
) -> "None":
    """Verify LitestarMCP.on_shutdown closes providers once per lifespan even after POST /mcp."""
    close_events: list[str] = []
    lifespan_closes = 0

    class _SingleClosePerLifespanProvider(_DuplicatePingProvider):
        async def close(self) -> "None":
            nonlocal lifespan_closes
            lifespan_closes += 1
            close_events.append(self._name)
            if lifespan_closes > 1:
                msg = "provider closed twice in one lifespan"
                raise RuntimeError(msg)

    plugin = LitestarMCP(config=MCPConfig(providers=[_SingleClosePerLifespanProvider("once")]))
    app = Litestar(plugins=[plugin], **NO_LOGGING_KWARGS)

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.plugin"):
        with TestClient(app=app) as client:
            if request_kind == "tools_list":
                res = mcp_post(client, "tools/list", {})
                assert res.status_code == 200
            else:
                res = client.post("/mcp", content=b"{bad", headers={"Content-Type": "application/json"})
                assert res.status_code == 400
        assert close_events == ["once"]
        assert not caplog.records

        lifespan_closes = 0
        with TestClient(app=app) as client:
            res = mcp_post(client, "tools/list", {})
            assert res.status_code == 200
        assert close_events == ["once", "once"]
        assert not caplog.records


def test_composition_modules_stay_lazy_on_unconfigured_imports() -> "None":
    """Verify importing litestar_mcp and running unconfigured MCP leaves composition modules unloaded."""
    forbidden = (
        "litestar_mcp.mcp.providers",
        "litestar_mcp.mcp.transforms",
        "litestar_mcp.mcp.codemode",
        "litestar_mcp.mcp.proxy",
        "litestar_mcp.mcp.openapi_import",
    )

    def _is_target(mod_name: "str") -> "bool":
        return mod_name in {"litestar_mcp", "litestar_mcp.mcp"} or mod_name.startswith("litestar_mcp.mcp.")

    saved_modules = {name: sys.modules[name] for name in list(sys.modules.keys()) if _is_target(name)}
    for name in saved_modules:
        sys.modules.pop(name, None)

    try:
        import litestar_mcp
        import litestar_mcp.mcp.app as app_mod

        assert litestar_mcp is not None
        assert [m for m in forbidden if m in sys.modules] == []

        srv = app_mod.MCP("plain", logging_config=None)

        @srv.tool()
        def echo(msg: "str") -> "str":
            return msg

        _ = srv.app
        assert srv.plugin.registry.has_pipeline is False
        assert [m for m in forbidden if m in sys.modules] == []
    finally:
        for name in list(sys.modules.keys()):
            if _is_target(name):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_visibility", [False, True])
async def test_service_pipeline_resources_read_prefers_all_static_over_templates(with_visibility: "bool") -> "None":
    """Verify `_resources_read_pipeline` matches static resources across all external providers before templates."""
    server = MCP("res-precedence", logging_config=None)

    async def tpl_list_templates(_ctx: "MCPRequestContext | None") -> "list[ResourceTemplateDescriptor]":
        return [
            ResourceTemplateDescriptor(
                uri_template="items://{item_id}",
                name="item_tpl",
                tags=("public",),
                source_provider="tpl_provider",
            )
        ]

    async def tpl_read(
        uri: "str",
        _ctx: "MCPRequestContext | None",
        _ver: "str | None",
        _exact: "bool",
    ) -> "dict[str, Any]":
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"from-template:{uri}"}]}

    async def static_list_resources(_ctx: "MCPRequestContext | None") -> "list[ResourceDescriptor]":
        return [
            ResourceDescriptor(
                uri="items://special",
                name="special_static",
                tags=("public",),
                source_provider="static_provider",
            )
        ]

    async def static_read(
        uri: "str",
        _ctx: "MCPRequestContext | None",
        _ver: "str | None",
        _exact: "bool",
    ) -> "dict[str, Any]":
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"from-static:{uri}"}]}

    server.add_provider(
        LocalProvider(
            name="tpl_provider",
            list_resource_templates=tpl_list_templates,
            read_resource=tpl_read,
        )
    )
    server.add_provider(
        LocalProvider(
            name="static_provider",
            list_resources=static_list_resources,
            read_resource=static_read,
        )
    )
    if with_visibility:
        server.add_transform(Visibility.allow(tags=["public"]))

    service = _make_service(server)
    static_out = await service.resources_read({"uri": "items://special"}, _ctx())
    assert static_out["contents"][0]["text"] == "from-static:items://special"

    tpl_out = await service.resources_read({"uri": "items://42"}, _ctx())
    assert tpl_out["contents"][0]["text"] == "from-template:items://42"


@pytest.mark.asyncio
async def test_service_pipeline_queued_task_preserves_version_and_exact_version() -> "None":
    """Verify queued task promotion persists `(tool_version, tool_exact_version)` and honors them on worker run."""
    submitted_calls: list[ToolTaskCall] = []

    class _StubTaskExecutor:
        def configure(self, app_config: "Any") -> "None":
            return None

        def bind(self, runtime: "MCPTaskRuntime") -> "None":
            return None

        async def submit(self, record: "TaskRecord", call: "ToolTaskCall") -> "None":
            submitted_calls.append(call)

        async def resume(self, call: "ToolTaskCall") -> "None":
            submitted_calls.append(call)

        async def cancel(self, record: "TaskRecord") -> "None":
            return None

    @mcp_tool("calc", version="1.0.0", task_support="optional")
    @get("/calc-v1", sync_to_thread=False)
    def calc_v1(x: FromQuery[int]) -> "dict[str, int]":
        return {"v1": x}

    @mcp_tool("calc", version="2.0.0", task_support="optional")
    @get("/calc-v2", sync_to_thread=False)
    def calc_v2(x: FromQuery[int]) -> "dict[str, int]":
        return {"v2": x}

    @mcp_tool("unver_op", task_support="optional")
    @get("/unver-op", sync_to_thread=False)
    def unver_op() -> "dict[str, str]":
        return {"mode": "unversioned"}

    @mcp_tool("unver_op", version="2.0.0", task_support="optional")
    @get("/unver-op-v2", sync_to_thread=False)
    def unver_op_v2() -> "dict[str, str]":
        return {"mode": "v2"}

    executor = _StubTaskExecutor()
    config = MCPConfig(
        tasks=MCPTaskConfig(executor=executor),
        transforms=[VersionFilter(max_version="1.0.0", include_unversioned=True)],
    )
    plugin = LitestarMCP(config=config)
    app = Litestar(route_handlers=[calc_v1, calc_v2, unver_op, unver_op_v2], plugins=[plugin], **NO_LOGGING_KWARGS)
    assert app is not None
    assert plugin.task_store is not None

    service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
        task_store=plugin.task_store,
        skill_catalog=plugin.skill_catalog,
    )
    task_ctx = _ctx(
        owner_id="alice",
        client_capabilities={"extensions": {TASKS_EXTENSION: {}}},
    )

    v1_task_res = await service.tools_call(
        {"name": "calc", "arguments": {"x": 7}, "_meta": {VERSION_META_KEY: "1.0.0"}},
        task_ctx,
    )
    assert v1_task_res["resultType"] == "task"
    assert len(submitted_calls) == 1
    assert submitted_calls[0].tool_version == "1.0.0"
    assert submitted_calls[0].tool_exact_version is True

    await service.run_task_attempt(submitted_calls[0], None)
    v1_record = await plugin.task_store.get_result(submitted_calls[0].task_id, "alice")
    assert v1_record.status == "completed"
    assert v1_record.result is not None
    assert json.loads(v1_record.result["content"][0]["text"]) == {"v1": 7}

    unver_task_res = await service.tools_call({"name": "unver_op", "arguments": {}}, task_ctx)
    assert unver_task_res["resultType"] == "task"
    assert len(submitted_calls) == 2
    assert submitted_calls[1].tool_version is None
    assert submitted_calls[1].tool_exact_version is True

    await service.run_task_attempt(submitted_calls[1], None)
    unver_record = await plugin.task_store.get_result(submitted_calls[1].task_id, "alice")
    assert unver_record.status == "completed"
    assert unver_record.result is not None
    assert json.loads(unver_record.result["content"][0]["text"]) == {"mode": "unversioned"}

    missing_unver_record = await plugin.task_store.create("alice", local=False)
    missing_call = ToolTaskCall(
        task_id=missing_unver_record.task_id,
        tool_name="calc",
        tool_version=None,
        tool_exact_version=True,
        arguments={"x": 1},
        owner_id="alice",
    )
    await service.run_task_attempt(missing_call, None)
    failed_record = await plugin.task_store.get_result(missing_unver_record.task_id, "alice")
    assert failed_record.status == "failed"
    assert failed_record.error is not None
    assert failed_record.error.code == INVALID_PARAMS


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt"])
async def test_service_pipeline_mounted_child_exact_unversioned_via_parent_version_filter(kind: "str") -> "None":
    """Verify parent `VersionFilter` dispatching unversioned child primitives never falls back to hidden `2.0.0`."""
    child = MCP("child-ver", logging_config=None)

    @child.tool("op")
    def op_unver() -> "str":
        return "child-tool-unver"

    @child.tool("op", version="2.0.0")
    def op_v2() -> "str":
        return "child-tool-v2"

    @child.resource("child://doc", name="doc")
    def doc_unver() -> "str":
        return "child-res-unver"

    @child.resource("child://doc", name="doc", version="2.0.0")
    def doc_v2() -> "str":
        return "child-res-v2"

    @child.resource("child://items/{item_id}", name="item")
    def tpl_unver(item_id: "str") -> "str":
        return f"child-tpl-unver:{item_id}"

    @child.resource("child://items/{item_id}", name="item", version="2.0.0")
    def tpl_v2(item_id: "str") -> "str":
        return f"child-tpl-v2:{item_id}"

    @child.prompt("ask")
    def ask_unver() -> "str":
        return "child-prompt-unver"

    @child.prompt("ask", version="2.0.0")
    def ask_v2() -> "str":
        return "child-prompt-v2"

    parent = MCP("parent-ver", logging_config=None)
    parent.mount(child, namespace="sub")
    parent.add_transform(VersionFilter(max_version="1.0.0", include_unversioned=True))
    service = _make_service(parent)
    ctx = _ctx()

    if kind == "tool":
        res = await service.tools_call({"name": "sub_op", "arguments": {}}, ctx)
        assert res["content"][0]["text"] == "child-tool-unver"
    elif kind == "resource":
        res = await service.resources_read({"uri": "child://sub/doc"}, ctx)
        assert res["contents"][0]["text"] == "child-res-unver"
    elif kind == "template":
        res = await service.resources_read({"uri": "child://sub/items/12"}, ctx)
        assert res["contents"][0]["text"] == "child-tpl-unver:12"
    else:
        res = await service.prompts_get({"name": "sub_ask", "arguments": {}}, ctx)
        assert res["messages"][0]["content"]["text"] == "child-prompt-unver"

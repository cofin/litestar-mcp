"""Unit tests for completion registry, elicitation route dependencies, task store sizing, and route guards."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import msgspec
import pytest
from litestar import Controller, Litestar, Router, get, post
from litestar.params import FromQuery
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, MCPTaskConfig, _compat
from litestar_mcp.core.jsonrpc import METHOD_NOT_FOUND
from litestar_mcp.mcp.completions import CompletionRef, CompletionRegistration, mcp_completion
from litestar_mcp.mcp.elicitation import Elicit, Resolve
from litestar_mcp.mcp.plugin import _attach_elicitation_dependencies
from litestar_mcp.mcp.registry import Registry
from litestar_mcp.utils import mcp_tool
from tests.unit.conftest import get_handler_from_app, mcp_post


class _ApprovalPayload(msgspec.Struct):
    """Structured approval payload used to test declarative elicitation wiring."""

    approved: bool
    """Whether the action is approved."""
    reason: str = ""
    """Optional approval rationale."""


def test_registry_register_completion_populates_registry_and_notifies_listeners() -> None:
    """Registering a completion on `Registry` stores it and triggers change callbacks."""
    registry = Registry()
    changes: list[str] = []
    registry.register_change_callback(lambda: changes.append("changed"))

    @mcp_completion(prompt="summarize", argument="topic")
    def complete_topic(value: str) -> list[str]:
        return [f"{value}-summary"]

    registrations = registry.register_completion(complete_topic)

    assert len(registrations) == 1
    assert isinstance(registrations[0], CompletionRegistration)
    assert changes == ["changed"]
    resolved = registry.completions.resolve(CompletionRef(type="ref/prompt", name="summarize"), "topic")
    assert resolved is not None
    assert resolved.handler is complete_topic


def test_plugin_completions_config_init_and_post_startup_invalidation() -> None:
    """`LitestarMCP` registers completions from config, `__init__`, and `register_completion`."""

    @mcp_completion(prompt="review", argument="target")
    def config_complete(value: str) -> list[str]:
        return [f"cfg:{value}"]

    @mcp_completion(resource_template="repo://{owner}/{name}", argument="owner")
    def init_complete(value: str) -> list[str]:
        return [f"init:{value}"]

    def dynamic_complete(value: str) -> list[str]:
        return [f"dyn:{value}"]

    invalidations: list[str] = []

    class _StubMiddleware:
        def invalidate(self) -> None:
            invalidations.append("invalidated")

        async def __call__(
            self,
            request: Any,
            context: Any,
            call_next: Callable[[Any, Any], Awaitable[dict[str, Any] | None]],
        ) -> dict[str, Any] | None:
            return await call_next(request, context)

    plugin = LitestarMCP(
        config=MCPConfig(completions=[config_complete], middleware=[_StubMiddleware()]),
        completions=[init_complete],
    )
    assert plugin.registry.completions.resolve(CompletionRef(type="ref/prompt", name="review"), "target") is not None
    assert (
        plugin.registry.completions.resolve(
            CompletionRef(type="ref/resource", uri="repo://{owner}/{name}"),
            "owner",
        )
        is not None
    )

    app = Litestar(plugins=[plugin])
    with TestClient(app=app):
        app.state.mcp_router = object()
        regs = plugin.register_completion(dynamic_complete, prompt="deploy", argument="env")

    assert len(regs) == 1
    assert not hasattr(app.state, "mcp_router")
    assert invalidations == ["invalidated"]
    resolved = plugin.registry.completions.resolve(CompletionRef(type="ref/prompt", name="deploy"), "env")
    assert resolved is not None
    assert resolved.handler is dynamic_complete


@pytest.mark.parametrize("max_tasks", [1, 16, 64])
def test_plugin_passes_max_tasks_per_owner_to_task_store(max_tasks: int) -> None:
    """`LitestarMCP` forwards `MCPTaskConfig.max_tasks_per_owner` into `MCPTaskStore`."""
    plugin = LitestarMCP(config=MCPConfig(tasks=MCPTaskConfig(max_tasks_per_owner=max_tasks)))

    assert plugin.task_store is not None
    assert plugin.task_store.max_tasks_per_owner == max_tasks


@pytest.mark.parametrize("http_method", ["GET", "POST"])
def test_elicitation_route_mounts_cleanly_and_registers_dependency(http_method: str) -> None:
    """Route handlers with `Annotated[Struct, Elicit(...)]` mount and resolve DI providers."""

    def _custom_resolve() -> _ApprovalPayload:
        return _ApprovalPayload(approved=True, reason="resolved")

    if http_method == "GET":

        @get("/deploy", mcp_tool="deploy_action", sync_to_thread=False)
        def deploy_handler(
            target: FromQuery[str],
            approval: Annotated[_ApprovalPayload, Elicit("Approve deployment?")],
            custom: Annotated[_ApprovalPayload, Resolve(_custom_resolve)],
        ) -> dict[str, Any]:
            return {"target": target, "approved": approval.approved, "custom": custom.approved}

    else:

        @post("/deploy", mcp_tool="deploy_action", sync_to_thread=False)
        def deploy_handler(
            target: FromQuery[str],
            approval: Annotated[_ApprovalPayload, Elicit("Approve deployment?")],
            custom: Annotated[_ApprovalPayload, Resolve(_custom_resolve)],
        ) -> dict[str, Any]:
            return {"target": target, "approved": approval.approved, "custom": custom.approved}

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[deploy_handler], plugins=[plugin])
    mounted = get_handler_from_app(app, "/deploy", method=http_method)
    resolved_deps = _compat.resolve_handler_dependencies(mounted)

    assert "approval" in resolved_deps
    assert "custom" in resolved_deps

    with TestClient(app=app) as client:
        tools_res = mcp_post(client, "tools/list", {}).json()
        tool_entry = next(item for item in tools_res["result"]["tools"] if item["name"] == "deploy_action")
        properties = tool_entry["inputSchema"].get("properties", {})
        assert "target" in properties
        assert "approval" not in properties
        assert "custom" not in properties


def test_elicitation_route_preserves_explicit_user_dependency() -> None:
    """`_attach_elicitation_dependencies` preserves caller-supplied `dependencies` overrides."""
    sentinel = _ApprovalPayload(approved=True, reason="explicit-provider")

    def provide_approval() -> _ApprovalPayload:
        return sentinel

    @get(
        "/explicit-deploy",
        mcp_tool="explicit_deploy",
        dependencies={
            "approval": _compat.make_provider(provide_approval, key="approval", scope="handler", sync_to_thread=False)
        },
        sync_to_thread=False,
    )
    def explicit_deploy(
        approval: Annotated[_ApprovalPayload, Elicit("Approve?")],
    ) -> dict[str, Any]:
        return {"approved": approval.approved, "reason": approval.reason}

    app = Litestar(route_handlers=[explicit_deploy], plugins=[LitestarMCP()])
    with TestClient(app=app) as client:
        response = client.get("/explicit-deploy")
        assert response.status_code == 200
        assert response.json() == {"approved": True, "reason": "explicit-provider"}


def test_elicitation_controller_and_dynamic_handler_mount_cleanly() -> None:
    """Controller tool methods and dynamic handlers attach elicitation dependencies before registration."""

    class _DeployController(Controller):
        path = "/ctrl"

        @mcp_tool(name="ctrl_deploy")
        @get("/deploy", sync_to_thread=False)
        def deploy(
            self,
            approval: Annotated[_ApprovalPayload, Elicit("Approve controller deploy?")],
        ) -> dict[str, Any]:
            return {"approved": approval.approved}

    @get("/dyn-deploy", mcp_tool="dyn_deploy", sync_to_thread=False)
    def dyn_deploy(
        approval: Annotated[_ApprovalPayload, Elicit("Approve dynamic deploy?")],
    ) -> dict[str, Any]:
        return {"approved": approval.approved}

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[_DeployController], plugins=[plugin])
    with TestClient(app=app):
        plugin.register_dynamic_handler(dyn_deploy)

    ctrl_handler = get_handler_from_app(app, "/ctrl/deploy", method="GET")
    dyn_handler = plugin.discovered_tools["dyn_deploy"]
    assert "approval" in _compat.resolve_handler_dependencies(ctrl_handler)
    assert "approval" in _compat.resolve_handler_dependencies(dyn_handler)


@pytest.mark.parametrize("nesting", ["single_router", "nested_router"])
def test_elicitation_and_resolve_on_routed_controllers_mount_cleanly(nesting: str) -> None:
    """Controllers with Elicit and Resolve inside single or nested routers wire DI cleanly and stay isolated."""

    def _custom_resolve() -> _ApprovalPayload:
        return _ApprovalPayload(approved=True, reason="routed-resolved")

    class _RoutedDeployController(Controller):
        path = "/ctrl"

        @mcp_tool(name="routed_deploy")
        @get("/deploy", sync_to_thread=False)
        def deploy(
            self,
            target: FromQuery[str],
            approval: Annotated[_ApprovalPayload, Elicit("Approve routed deploy?")],
            custom: Annotated[_ApprovalPayload, Resolve(_custom_resolve)],
        ) -> dict[str, Any]:
            return {"target": target, "approved": approval.approved, "custom": custom.approved}

    inner_router = Router(path="/api", route_handlers=[_RoutedDeployController])
    mounted_router = inner_router if nesting == "single_router" else Router(path="/v1", route_handlers=[inner_router])
    expected_path = "/api/ctrl/deploy" if nesting == "single_router" else "/v1/api/ctrl/deploy"
    original_inner_handlers = getattr(inner_router, "route_handlers", None)
    original_deploy_deps = _RoutedDeployController.deploy.dependencies

    app_one = Litestar(route_handlers=[mounted_router], plugins=[LitestarMCP()])
    app_two = Litestar(route_handlers=[mounted_router], plugins=[LitestarMCP()])

    def _assert_mounted(app: Litestar) -> None:
        handler = get_handler_from_app(app, expected_path, method="GET")
        resolved_deps = _compat.resolve_handler_dependencies(handler)
        assert "approval" in resolved_deps
        assert "custom" in resolved_deps

        with TestClient(app=app) as client:
            tools_res = mcp_post(client, "tools/list", {}).json()
            tool_entry = next(item for item in tools_res["result"]["tools"] if item["name"] == "routed_deploy")
            properties = tool_entry["inputSchema"].get("properties", {})
            assert "target" in properties
            assert "approval" not in properties
            assert "custom" not in properties

    _assert_mounted(app_one)
    _assert_mounted(app_two)

    assert _RoutedDeployController.deploy.dependencies == original_deploy_deps
    if original_inner_handlers is not None:
        assert getattr(inner_router, "route_handlers", None) == original_inner_handlers


def test_attach_elicitation_dependencies_skips_synthesized_tool_handlers() -> None:
    """Synthesized `@mcp.tool` / `Tool` endpoints skip `Provide` attachment."""

    @get("/synth", opt={"_mcp_synthesized_tool": True}, sync_to_thread=False)
    def synth_endpoint(
        approval: Annotated[_ApprovalPayload, Elicit("Approve?")],
    ) -> dict[str, Any]:
        return {"approved": approval.approved}

    initial_deps = synth_endpoint.dependencies
    _attach_elicitation_dependencies(synth_endpoint)

    assert not initial_deps
    assert not synth_endpoint.dependencies


@pytest.mark.parametrize("method", ["tasks/list", "tasks/result"])
def test_modern_2026_rejects_removed_task_methods_with_404_and_method_not_found(method: str) -> None:
    """MCP `2026-07-28` Streamable HTTP requests reject `tasks/list` and `tasks/result` with 404 and -32601."""
    params: dict[str, Any] = {} if method == "tasks/list" else {"taskId": "task-123"}
    app = Litestar(plugins=[LitestarMCP(MCPConfig(tasks=True))])
    with TestClient(app=app) as client:
        response = mcp_post(client, method, params)

    assert response.status_code == 404
    payload = response.json()
    assert payload["error"]["code"] == METHOD_NOT_FOUND

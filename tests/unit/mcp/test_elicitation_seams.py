"""Unit tests for declarative elicitation signature, tool, and standalone MCP seams."""

import ast
import sys
from pathlib import Path
from typing import Annotated, Any, get_type_hints

import msgspec
import pytest
from litestar import Litestar, post
from litestar.di import NamedDependency
from litestar.params import FromQuery, QueryParameter
from litestar.routes import HTTPRoute
from litestar.testing import RequestFactory

from litestar_mcp._compat import make_provider
from litestar_mcp.core.context import MCP_REQUEST_CONTEXT_STATE_KEY, ToolContext
from litestar_mcp.core.tools import Tool, ToolArgumentError, tool
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.completions import CompletionRegistration
from litestar_mcp.mcp.config import MCPConfig
from litestar_mcp.mcp.elicitation import Elicit, Resolve
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.utils.handler_signature import (
    get_advertised_handler_parameters,
    has_elicitation_marker,
    normalize_synthesized_handler_signature,
)


class _ApprovalPayload(msgspec.Struct):
    approved: bool
    note: str = ""


def _resolve_region() -> str:
    return "us-east"


def _provide_service() -> str:
    return "svc"


def _sample_marker_annotations(
    elicit_str: Annotated[str, Elicit("x")],
    elicit_inner_opt: Annotated[str | None, Elicit("x")],
    elicit_outer_opt: Annotated[str, Elicit("x")] | None,
    elicit_struct: Annotated[_ApprovalPayload, Elicit("Confirm")],
    elicit_struct_opt: Annotated[_ApprovalPayload, Elicit("Confirm")] | None,
    resolve_int: Annotated[int, Resolve(_resolve_region)],
    resolve_int_opt: Annotated[int, Resolve(_resolve_region)] | None,
    elicit_multi: Annotated[str, "extra", Elicit("x")],
    plain_str: str,
    plain_opt: str | None,
    plain_param: Annotated[str, QueryParameter(description="plain")],
    plain_param_opt: Annotated[str, QueryParameter(description="plain")] | None,
) -> None:
    return None


_MARKER_HINTS = get_type_hints(_sample_marker_annotations, include_extras=True)


@pytest.mark.parametrize(
    ("param_name", "expected"),
    [
        ("elicit_str", True),
        ("elicit_inner_opt", True),
        ("elicit_outer_opt", True),
        ("elicit_struct", True),
        ("elicit_struct_opt", True),
        ("resolve_int", True),
        ("resolve_int_opt", True),
        ("elicit_multi", True),
        ("plain_str", False),
        ("plain_opt", False),
        ("plain_param", False),
        ("plain_param_opt", False),
    ],
)
def test_has_elicitation_marker_detection(param_name: str, expected: bool) -> None:
    assert has_elicitation_marker(_MARKER_HINTS[param_name]) is expected


def test_advertised_handler_parameters_omits_elicit_and_resolve() -> None:
    @post(
        "/deploy",
        opt={"mcp_tool": "deploy"},
        dependencies={"svc": make_provider(_provide_service, key="svc", scope="handler", sync_to_thread=False)},
    )
    async def deploy_handler(
        target: FromQuery[str],
        svc: NamedDependency[str],
        approval: Annotated[_ApprovalPayload, Elicit("Approve deploy?")],
        region: Annotated[str, Resolve(_resolve_region)],
        dry_run: FromQuery[bool] = False,
    ) -> dict[str, Any]:
        return {"target": target, "svc": svc, "approved": approval.approved, "region": region, "dry_run": dry_run}

    app = Litestar(route_handlers=[deploy_handler], plugins=[LitestarMCP()])
    route = next(r for r in app.routes if isinstance(r, HTTPRoute) and r.path == "/deploy")
    handler = route.route_handlers[0]
    advertised = get_advertised_handler_parameters(handler)
    assert [param.python_name for param in advertised] == ["target", "dry_run"]


def test_normalize_synthesized_handler_signature_skips_elicitation_markers() -> None:
    def source(
        query: str,
        data: Annotated[str, Elicit("Provide secret")],
        resolved: Annotated[str, Resolve(_resolve_region)],
    ) -> dict[str, str]:
        return {"query": query, "data": data, "resolved": resolved}

    def wrapper(
        query: str,
        data: Annotated[str, Elicit("Provide secret")],
        resolved: Annotated[str, Resolve(_resolve_region)],
    ) -> dict[str, str]:
        return source(query, data, resolved)

    normalized = normalize_synthesized_handler_signature(wrapper, source, allow_body=False)
    annotations = normalized.__annotations__
    assert "data" in annotations
    assert "_mcp_param_data" not in annotations
    assert annotations["data"] == Annotated[str, Elicit("Provide secret")]
    assert annotations["resolved"] == Annotated[str, Resolve(_resolve_region)]


@pytest.mark.asyncio
async def test_core_tool_excludes_elicitation_params_and_injects_from_context() -> None:
    @tool(dependencies={"svc": make_provider(_provide_service, key="svc", scope="handler", sync_to_thread=False)})
    async def deploy(
        target: str,
        svc: str,
        ctx: ToolContext,
        approval: Annotated[bool, Elicit("Approve deploy?")],
        region: Annotated[str, Resolve(_resolve_region)] = "fallback-region",
    ) -> dict[str, Any]:
        return {
            "target": target,
            "svc": svc,
            "has_ctx": isinstance(ctx, ToolContext),
            "approval": approval,
            "region": region,
        }

    assert isinstance(deploy, Tool)
    assert list(deploy.parameters["properties"].keys()) == ["target"]
    assert deploy.parameters["required"] == ["target"]

    with pytest.raises(ToolArgumentError, match="unexpected injected parameter"):
        await deploy.execute({"target": "prod", "approval": True})

    with pytest.raises(RuntimeError, match="approval"):
        await deploy.execute({"target": "prod"})

    mcp_ctx: Any = MCPRequestContext(client_id="client-1", owner_id="alice")
    mcp_ctx._elicitation_values = {"approval": True}
    result = await deploy.execute({"target": "prod"}, context=ToolContext(mcp_context=mcp_ctx))

    assert result == {
        "target": "prod",
        "svc": "svc",
        "has_ctx": True,
        "approval": True,
        "region": "fallback-region",
    }


def test_core_tools_has_zero_top_level_mcp_imports() -> None:
    import litestar_mcp.core.tools as tools_mod

    source = Path(tools_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=tools_mod.__file__)
    top_level_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.append(node.module)
    assert not [
        name for name in top_level_imports if name == "litestar_mcp.mcp" or name.startswith("litestar_mcp.mcp.")
    ]

    saved_elicitation = sys.modules.pop("litestar_mcp.mcp.elicitation", None)
    try:
        assert "litestar_mcp.mcp.elicitation" not in sys.modules
        _ = Tool(lambda x: x)
        assert "litestar_mcp.mcp.elicitation" not in sys.modules
    finally:
        if saved_elicitation is not None:
            sys.modules["litestar_mcp.mcp.elicitation"] = saved_elicitation


@pytest.mark.asyncio
async def test_standalone_mcp_tool_excludes_and_injects_elicitation_params() -> None:
    mcp = MCP("elicitation-seams")

    @mcp.tool()
    async def release(
        service: str,
        approval: Annotated[bool, Elicit("Approve release?")],
        note: Annotated[str, Resolve(_resolve_region)] = "default-note",
        **extra: Any,
    ) -> dict[str, Any]:
        return {"service": service, "approval": approval, "note": note, "extra": extra}

    route = next(
        r
        for r in mcp.app.routes
        if isinstance(r, HTTPRoute) and r.route_handlers[0].opt.get(mcp.config.opt_keys.tool) == "release"
    )
    handler = route.route_handlers[0]
    advertised = get_advertised_handler_parameters(handler)
    assert [param.python_name for param in advertised] == ["service"]
    typed_params = handler.opt["_mcp_typed_tool_parameters"]
    assert [param.python_name for param in typed_params] == ["service"]

    spoofed_req = RequestFactory().post("/mcp/internal/tools/release", data={"service": "api", "approval": True})
    with pytest.raises(ToolArgumentError, match="unexpected injected parameter"):
        await handler.fn(request=spoofed_req)

    valid_req = RequestFactory().post("/mcp/internal/tools/release", data={"service": "api", "region": "us"})
    with pytest.raises(RuntimeError, match="approval"):
        await handler.fn(request=valid_req)

    mcp_ctx: Any = MCPRequestContext(client_id="client-1", owner_id="alice")
    mcp_ctx._elicitation_values = {"approval": True}
    valid_req.scope.setdefault("state", {})[MCP_REQUEST_CONTEXT_STATE_KEY] = mcp_ctx
    response = await handler.fn(request=valid_req)

    assert response.content == {
        "service": "api",
        "approval": True,
        "note": "default-note",
        "extra": {"region": "us"},
    }


def test_mcp_completion_decorator_registers_bare_and_parameterized() -> None:
    recorded: list[tuple[Any, dict[str, Any]]] = []

    class _StubPlugin(LitestarMCP):
        def register_completion(
            self,
            handler: Any,
            *,
            prompt: str | None = None,
            resource_template: str | None = None,
            argument: str | None = None,
            dependencies: Any = None,
        ) -> tuple[CompletionRegistration, ...]:
            recorded.append(
                (
                    handler,
                    {
                        "prompt": prompt,
                        "resource_template": resource_template,
                        "argument": argument,
                        "dependencies": dependencies,
                    },
                )
            )
            return super().register_completion(
                handler,
                prompt=prompt,
                resource_template=resource_template,
                argument=argument,
                dependencies=dependencies,
            )

    stub_plugin = _StubPlugin(config=MCPConfig())
    mcp = MCP("completions-stub", plugins=[stub_plugin])

    @mcp.completion
    def complete_default(value: str) -> list[str]:
        return [value]

    dep_override = {"dep": make_provider(_provide_service, key="dep", scope="handler", sync_to_thread=False)}

    @mcp.completion(prompt="greet", argument="name", dependencies=dep_override)
    def complete_prompt(value: str) -> list[str]:
        return [value]

    @mcp.completion(resource_template="users://{user_id}", argument="user_id")
    def complete_resource(value: str) -> list[str]:
        return [value]

    assert complete_default("a") == ["a"]
    assert complete_prompt("b") == ["b"]
    assert complete_resource("c") == ["c"]
    assert recorded == [
        (
            complete_default,
            {"prompt": None, "resource_template": None, "argument": None, "dependencies": None},
        ),
        (
            complete_prompt,
            {"prompt": "greet", "resource_template": None, "argument": "name", "dependencies": dep_override},
        ),
        (
            complete_resource,
            {"prompt": None, "resource_template": "users://{user_id}", "argument": "user_id", "dependencies": None},
        ),
    ]

    bad_handler: Any = "not-callable"
    with pytest.raises(TypeError, match="callable"):
        mcp.completion(bad_handler)

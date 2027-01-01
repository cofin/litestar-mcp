"""Unit tests for `litestar_mcp.mcp.completions` models, decorator, and registry."""

import ast
from pathlib import Path
from typing import Any, cast

import pytest
from litestar import Litestar, Request, get
from litestar.connection import ASGIConnection
from litestar.di import NamedDependency
from litestar.testing import RequestFactory

from litestar_mcp._compat import make_provider
from litestar_mcp.mcp.completions import (
    MAX_COMPLETION_VALUES,
    CompletionArgument,
    CompletionContext,
    CompletionRef,
    CompletionRegistration,
    CompletionRegistry,
    CompletionResult,
    mcp_completion,
    normalize_completion_result,
)
from litestar_mcp.mcp.service import MCPRequestContext

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("kwargs", "expected_target"),
    [
        ({"type": "ref/prompt", "name": "code_review"}, "code_review"),
        ({"type": "ref/resource", "uri": "repo://{owner}/{repo}"}, "repo://{owner}/{repo}"),
    ],
)
def test_completion_ref_valid(kwargs: dict[str, Any], expected_target: str) -> None:
    """Valid prompt and resource CompletionRef instances expose their target."""
    ref = CompletionRef(**kwargs)
    assert ref.target == expected_target


@pytest.mark.parametrize(
    "kwargs",
    [
        {"type": "ref/prompt"},
        {"type": "ref/prompt", "name": ""},
        {"type": "ref/prompt", "name": "   "},
        {"type": "ref/prompt", "name": "code_review", "uri": "file://{path}"},
        {"type": "ref/resource"},
        {"type": "ref/resource", "uri": ""},
        {"type": "ref/resource", "uri": "   "},
        {"type": "ref/resource", "uri": "file://{path}", "name": "code_review"},
        {"type": "ref/unknown", "name": "code_review"},
    ],
)
def test_completion_ref_invalid(kwargs: dict[str, Any]) -> None:
    """Invalid CompletionRef combinations and empty identifiers raise ValueError."""
    with pytest.raises(ValueError):
        CompletionRef(**kwargs)


@pytest.mark.parametrize(
    ("raw", "expected_values", "expected_total", "expected_has_more", "expected_dict"),
    [
        (None, (), 0, False, {"values": [], "hasMore": False, "total": 0}),
        (["py", "rs"], ("py", "rs"), 2, False, {"values": ["py", "rs"], "hasMore": False, "total": 2}),
        (("a", "b", "c"), ("a", "b", "c"), 3, False, {"values": ["a", "b", "c"], "hasMore": False, "total": 3}),
        (
            {"values": ["alpha", "beta"], "total": 10, "hasMore": True},
            ("alpha", "beta"),
            10,
            True,
            {"values": ["alpha", "beta"], "hasMore": True, "total": 10},
        ),
        ({"values": ["one"], "has_more": False}, ("one",), None, False, {"values": ["one"], "hasMore": False}),
        (
            CompletionResult(values=("x", "y"), total=5, has_more=True),
            ("x", "y"),
            5,
            True,
            {"values": ["x", "y"], "hasMore": True, "total": 5},
        ),
        (
            [f"item-{i}" for i in range(150)],
            tuple(f"item-{i}" for i in range(MAX_COMPLETION_VALUES)),
            150,
            True,
            {"values": [f"item-{i}" for i in range(MAX_COMPLETION_VALUES)], "hasMore": True, "total": 150},
        ),
        (
            CompletionResult(values=tuple(f"r-{i}" for i in range(150))),
            tuple(f"r-{i}" for i in range(MAX_COMPLETION_VALUES)),
            150,
            True,
            {"values": [f"r-{i}" for i in range(MAX_COMPLETION_VALUES)], "hasMore": True, "total": 150},
        ),
        (
            {"values": [f"d-{i}" for i in range(150)], "hasMore": False},
            tuple(f"d-{i}" for i in range(MAX_COMPLETION_VALUES)),
            150,
            True,
            {"values": [f"d-{i}" for i in range(MAX_COMPLETION_VALUES)], "hasMore": True, "total": 150},
        ),
    ],
)
def test_normalize_completion_result_valid(
    raw: Any,
    expected_values: tuple[str, ...],
    expected_total: int | None,
    expected_has_more: bool | None,
    expected_dict: dict[str, Any],
) -> None:
    """normalize_completion_result normalizes valid inputs and enforces the 100-item cap."""
    normalized = normalize_completion_result(raw)
    assert normalized.values == expected_values
    assert len(normalized.values) <= MAX_COMPLETION_VALUES
    assert normalized.total == expected_total
    assert normalized.has_more is expected_has_more
    assert normalized.to_mcp_dict() == expected_dict


@pytest.mark.parametrize(
    ("raw", "exc_type"),
    [
        ("bare-string", TypeError),
        (b"bare-bytes", TypeError),
        (bytearray(b"bare-bytearray"), TypeError),
        (["ok", 123], TypeError),
        (("ok", None), TypeError),
        (123, TypeError),
        ({"values": "not-a-sequence"}, TypeError),
        ({"values": ["ok", 42]}, TypeError),
        (CompletionResult(values=cast("Any", ("ok", 99))), TypeError),
        ({"missing": ["a"]}, ValueError),
        ({"values": ["a"], "total": -1}, ValueError),
        ({"values": ["a"], "total": True}, ValueError),
        ({"values": ["a"], "total": False}, ValueError),
        ({"values": ["a"], "hasMore": "yes"}, ValueError),
    ],
)
def test_normalize_completion_result_invalid(raw: Any, exc_type: type[Exception]) -> None:
    """normalize_completion_result rejects bare strings, non-strings, and invalid totals."""
    with pytest.raises(exc_type):
        normalize_completion_result(raw)


@pytest.mark.parametrize("bad_total", [-1, -100, True, False])
def test_completion_result_rejects_invalid_total(bad_total: Any) -> None:
    """CompletionResult rejects negative and boolean total values."""
    with pytest.raises(ValueError):
        CompletionResult(values=("a",), total=bad_total)


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"prompt": "p", "resource_template": "file://{path}"}, ValueError),
        ({"prompt": ""}, ValueError),
        ({"prompt": "   "}, ValueError),
        ({"resource_template": ""}, ValueError),
        ({"resource_template": "   "}, ValueError),
        ({"prompt": "p", "argument": ""}, ValueError),
        ({"prompt": "p", "argument": "   "}, ValueError),
        ({"argument": "lang"}, ValueError),
    ],
)
def test_mcp_completion_validation_errors(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """@mcp_completion rejects conflicting, empty, or orphan argument target specs."""
    with pytest.raises(exc_type):
        mcp_completion(**kwargs)


def test_completion_registry_specificity_cascade() -> None:
    """CompletionRegistry resolves exact argument, then target, then ref type, then wildcard."""
    registry = CompletionRegistry()
    had_handlers_initially = registry.has_handlers
    assert not had_handlers_initially

    prompt_ref = CompletionRef(type="ref/prompt", name="review")
    other_prompt_ref = CompletionRef(type="ref/prompt", name="summarize")
    resource_ref = CompletionRef(type="ref/resource", uri="repo://{owner}/{repo}")

    def wildcard_fn() -> list[str]:
        return ["wildcard"]

    def prompt_type_fn() -> list[str]:
        return ["prompt_type"]

    def review_prompt_fn() -> list[str]:
        return ["review_prompt"]

    def review_lang_fn() -> list[str]:
        return ["review_lang"]

    registry.register(wildcard_fn)
    assert registry.has_handlers
    match_prompt_wildcard = registry.resolve(prompt_ref, "language")
    match_resource_wildcard = registry.resolve(resource_ref, "owner")
    assert match_prompt_wildcard is not None
    assert match_prompt_wildcard.handler is wildcard_fn
    assert match_resource_wildcard is not None
    assert match_resource_wildcard.handler is wildcard_fn

    registry.register(CompletionRegistration(handler=prompt_type_fn, ref_type="ref/prompt"))
    match_prompt_type = registry.resolve(prompt_ref, "language")
    match_resource_fallback = registry.resolve(resource_ref, "owner")
    assert match_prompt_type is not None
    assert match_prompt_type.handler is prompt_type_fn
    assert match_resource_fallback is not None
    assert match_resource_fallback.handler is wildcard_fn

    registry.register(review_prompt_fn, prompt="review")
    match_review_target = registry.resolve(prompt_ref, "style")
    match_other_prompt = registry.resolve(other_prompt_ref, "style")
    assert match_review_target is not None
    assert match_review_target.handler is review_prompt_fn
    assert match_other_prompt is not None
    assert match_other_prompt.handler is prompt_type_fn

    registry.register(review_lang_fn, prompt="review", argument="language")
    match_review_arg = registry.resolve(prompt_ref, "language")
    match_review_other_arg = registry.resolve(prompt_ref, "style")
    assert match_review_arg is not None
    assert match_review_arg.handler is review_lang_fn
    assert match_review_other_arg is not None
    assert match_review_other_arg.handler is review_prompt_fn


def test_completion_registry_replaces_exact_key() -> None:
    """Registering a second handler for the exact same key replaces the earlier registration."""
    registry = CompletionRegistry()

    def first() -> list[str]:
        return ["first"]

    def second() -> list[str]:
        return ["second"]

    registry.register(first, prompt="review", argument="language")
    registry.register(second, prompt="review", argument="language")

    assert len(registry.entries) == 1
    resolved = registry.resolve(CompletionRef(type="ref/prompt", name="review"), "language")
    assert resolved is not None
    assert resolved.handler is second


def test_completion_registry_empty_resolve_returns_none() -> None:
    """Resolving on an empty registry returns None."""
    registry = CompletionRegistry()
    resolved = registry.resolve(CompletionRef(type="ref/prompt", name="review"), "language")
    assert resolved is None


def test_stacked_mcp_completion_decorator() -> None:
    """Stacked @mcp_completion decorators register one callback across multiple targets."""

    @mcp_completion(prompt="code_review", argument="repo")
    @mcp_completion(resource_template="repo://{owner}/{repo}", argument="repo")
    def complete_repo(value: str) -> list[str]:
        return [name for name in ("litestar", "litestar-mcp") if name.startswith(value)]

    attached = getattr(complete_repo, "_mcp_completions", None)
    assert isinstance(attached, list)
    assert len(attached) == 2

    registry = CompletionRegistry()
    registrations = registry.register(complete_repo)
    assert len(registrations) == 2
    assert len(registry.entries) == 2

    prompt_match = registry.resolve(CompletionRef(type="ref/prompt", name="code_review"), "repo")
    resource_match = registry.resolve(CompletionRef(type="ref/resource", uri="repo://{owner}/{repo}"), "repo")
    assert prompt_match is not None
    assert resource_match is not None
    assert prompt_match.handler is complete_repo
    assert resource_match.handler is complete_repo


def _make_async_completion_handler(captured: dict[str, Any]) -> Any:
    async def handler(
        ref: CompletionRef,
        argument: CompletionArgument,
        context: CompletionContext,
        name: str,
        value: str,
        context_arguments: dict[str, str],
        ctx: MCPRequestContext,
        request: Any,
        languages: NamedDependency[list[str]],
    ) -> list[str]:
        captured.update({
            "ref": ref,
            "argument": argument,
            "context": context,
            "name": name,
            "value": value,
            "context_arguments": context_arguments,
            "mcp_context": ctx,
            "request": request,
        })
        return [lang for lang in languages if lang.startswith(value)]

    return handler


def _make_sync_completion_handler(captured: dict[str, Any]) -> Any:
    def handler(
        ref: CompletionRef,
        argument: CompletionArgument,
        context: CompletionContext,
        name: str,
        value: str,
        context_arguments: dict[str, str],
        ctx: MCPRequestContext,
        request: Any,
        languages: NamedDependency[list[str]],
    ) -> list[str]:
        captured.update({
            "ref": ref,
            "argument": argument,
            "context": context,
            "name": name,
            "value": value,
            "context_arguments": context_arguments,
            "mcp_context": ctx,
            "request": request,
        })
        return [lang for lang in languages if lang.startswith(value)]

    return handler


@pytest.mark.anyio
@pytest.mark.parametrize("handler_factory", [_make_async_completion_handler, _make_sync_completion_handler])
async def test_completion_registry_invoke_injection_and_di(handler_factory: Any) -> None:
    """CompletionRegistry.invoke injects completion kwargs, MCPRequestContext, Request, and Litestar Provide DI."""

    def provide_languages() -> list[str]:
        return ["python", "rust", "typescript"]

    def provide_override() -> list[str]:
        return ["go", "zig"]

    @get("/ping", sync_to_thread=False)
    def ping() -> str:
        return "pong"

    app = Litestar(
        route_handlers=[ping],
        dependencies={
            "languages": make_provider(provide_languages, key="languages", scope="handler", sync_to_thread=False)
        },
    )
    request = RequestFactory(app=app).get("/mcp")
    mcp_ctx = MCPRequestContext(client_id="client-1", owner_id="user-1", request=request)
    captured: dict[str, Any] = {}
    handler = handler_factory(captured)

    registry = CompletionRegistry()
    (reg,) = registry.register(handler, prompt="code_review", argument="language")

    ref = CompletionRef(type="ref/prompt", name="code_review")
    argument = CompletionArgument(name="language", value="ru")
    context = CompletionContext(arguments={"framework": "litestar"})

    result = await registry.invoke(reg, ref=ref, argument=argument, context=context, mcp_context=mcp_ctx, app=app)

    assert result.values == ("rust",)
    assert result.total == 1
    assert result.has_more is False
    assert captured["ref"] is ref
    assert captured["argument"] is argument
    assert captured["context"] is context
    assert captured["name"] == "language"
    assert captured["value"] == "ru"
    assert captured["context_arguments"] == {"framework": "litestar"}
    assert captured["mcp_context"] is mcp_ctx
    assert captured["request"] is request

    (override_reg,) = registry.register(
        handler,
        prompt="code_review",
        argument="language",
        dependencies={
            "languages": make_provider(provide_override, key="languages", scope="handler", sync_to_thread=False)
        },
    )
    override_result = await registry.invoke(
        override_reg,
        ref=ref,
        argument=CompletionArgument(name="language", value="z"),
        context=context,
        mcp_context=mcp_ctx,
    )
    assert override_result.values == ("zig",)


@pytest.mark.anyio
async def test_completion_registry_invoke_named_mcp_context_and_app_di_without_request() -> None:
    """CompletionRegistry.invoke resolves app.dependencies when request is None and injects mcp_context by name."""

    def provide_env() -> list[str]:
        return ["staging", "production"]

    app = Litestar(
        dependencies={
            "environments": make_provider(provide_env, key="environments", scope="handler", sync_to_thread=False)
        }
    )
    mcp_ctx = MCPRequestContext(client_id="stdio-client", owner_id=None, request=None)

    def complete_env(value: str, mcp_context: Any, environments: list[str]) -> list[str]:
        assert mcp_context is mcp_ctx
        return [item for item in environments if item.startswith(value)]

    registry = CompletionRegistry()
    (reg,) = registry.register(complete_env, resource_template="env://{name}", argument="name")

    result = await registry.invoke(
        reg,
        ref=CompletionRef(type="ref/resource", uri="env://{name}"),
        argument=CompletionArgument(name="name", value="p"),
        mcp_context=mcp_ctx,
        app=app,
    )
    assert result.values == ("production",)


def test_completions_module_import_isolation() -> None:
    """litestar_mcp/mcp/completions.py has no top-level imports of utils, config, service, or plugin."""
    completions_path = Path(__file__).resolve().parents[2] / "litestar_mcp" / "mcp" / "completions.py"
    tree = ast.parse(completions_path.read_text(encoding="utf-8"), filename=str(completions_path))
    blocked_prefixes = (
        "litestar_mcp.utils",
        "litestar_mcp.mcp.config",
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.plugin",
    )
    top_level_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.append(node.module)

    violating = [mod for mod in top_level_imports if mod.startswith(blocked_prefixes)]
    assert not violating

    module_level_non_function_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Import):
                module_level_non_function_imports.extend(alias.name for alias in child.names)
            elif isinstance(child, ast.ImportFrom) and child.module:
                module_level_non_function_imports.append(child.module)

    nested_violating = [mod for mod in module_level_non_function_imports if mod.startswith(blocked_prefixes)]
    assert not nested_violating


@pytest.mark.anyio
@pytest.mark.parametrize("annotation_kind", ["runtime_request", "runtime_conn", "str_request", "str_conn_union"])
async def test_completion_registry_injects_generic_request_and_connection_annotations(annotation_kind: str) -> None:
    """CompletionRegistry.invoke injects Request/ASGIConnection for generic runtime and stringified annotations."""

    @get("/ping", sync_to_thread=False)
    def ping() -> str:
        return "pong"

    app = Litestar(route_handlers=[ping])
    request = RequestFactory(app=app).get("/mcp")
    mcp_ctx = MCPRequestContext(client_id="client-1", owner_id="user-1", request=request)
    captured: dict[str, Any] = {}

    def rt_req_handler(value: str, req: Request[Any, Any, Any]) -> list[str]:
        captured["req"] = req
        return [value]

    def rt_conn_handler(value: str, conn: ASGIConnection[Any, Any, Any, Any]) -> list[str]:
        captured["req"] = conn
        return [value]

    def str_req_handler(value: str, req: "Request[Any, Any, Any]") -> list[str]:
        captured["req"] = req
        return [value]

    def str_conn_handler(value: str, conn: "ASGIConnection[Any, Any, Any, Any] | None") -> list[str]:
        captured["req"] = conn
        return [value]

    handlers: dict[str, Any] = {
        "runtime_request": rt_req_handler,
        "runtime_conn": rt_conn_handler,
        "str_request": str_req_handler,
        "str_conn_union": str_conn_handler,
    }
    handler = handlers[annotation_kind]

    registry = CompletionRegistry()
    (reg,) = registry.register(handler, prompt="review", argument="topic")
    result = await registry.invoke(
        reg,
        ref=CompletionRef(type="ref/prompt", name="review"),
        argument=CompletionArgument(name="topic", value="mcp"),
        mcp_context=mcp_ctx,
        app=app,
    )
    assert result.values == ("mcp",)
    assert captured["req"] is request


@pytest.mark.anyio
@pytest.mark.parametrize(
    "attr_name", ["dishka_container", "wireup_container", "svcs_registry", "di_container", "container"]
)
async def test_completion_registry_resolves_app_state_container(attr_name: str) -> None:
    """CompletionRegistry resolves app-state containers without an inbound request."""

    class _Service:
        pass

    expected = _Service()

    class _Container:
        def get(self, _type: Any) -> _Service:
            return expected

    app = Litestar(route_handlers=[])
    setattr(app.state, attr_name, _Container())
    seen: dict[str, Any] = {}

    def handler(value: str, service: NamedDependency[_Service]) -> list[str]:
        seen["service"] = service
        return [value]

    registry = CompletionRegistry()
    (reg,) = registry.register(handler, prompt="review", argument="topic")
    result = await registry.invoke(
        reg,
        ref=CompletionRef(type="ref/prompt", name="review"),
        argument=CompletionArgument(name="topic", value="mcp"),
        app=app,
    )
    assert result.values == ("mcp",)
    assert seen["service"] is expected


@pytest.mark.anyio
async def test_completion_registry_invokes_without_request_or_app() -> None:
    """CompletionRegistry succeeds without an inbound request or app state."""

    def handler(value: str) -> list[str]:
        return [f"{value}-ok"]

    registry = CompletionRegistry()
    (reg,) = registry.register(handler, prompt="review", argument="topic")
    result = await registry.invoke(
        reg, ref=CompletionRef(type="ref/prompt", name="review"), argument=CompletionArgument(name="topic", value="mcp")
    )
    assert result.values == ("mcp-ok",)

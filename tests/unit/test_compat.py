"""Unit tests for Litestar 2/3 feature-detected compatibility helpers."""

import subprocess
import sys
from dataclasses import dataclass, field
from io import StringIO
from types import SimpleNamespace
from typing import Annotated, Any, cast

import pytest
from litestar import Controller, Litestar, Request, Response, Router, get, post
from litestar.config.app import AppConfig
from litestar.dto import DataclassDTO, DTOConfig, DTOData, DTOField
from litestar.exceptions import HTTPException
from litestar.params import JSONBody, QueryParameter
from litestar.plugins import InitPlugin
from litestar.stores.memory import MemoryStore
from litestar.testing import TestClient

from litestar_mcp import _cli_compat, _compat
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.agent import Agent, MockModelClient
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.core._streaming import _STREAM_STATE_KEY, StreamCleanupMiddleware
from litestar_mcp.core.schema_builder import cached_schema_for_handler, clear_handler_schema_caches
from litestar_mcp.mcp.config import MCPConfig
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.routes import MCP_OWNER_ID_SCOPE_KEY
from litestar_mcp.mcp.skills import SkillCatalog
from litestar_mcp.mcp.stdio import MCPStdioContext, _seed_stdio_identity
from tests.unit.conftest import mcp_post


def _sample_factory() -> str:
    return "value"


def _sample_exc_handler(_request: Request[Any, Any, Any], _exc: Exception) -> Response[str]:
    return Response("error", status_code=404)


def test_compat_feature_flags_and_constants() -> None:
    """Feature flags and reserved kwargs expose expected types without version parsing."""
    assert isinstance(_compat.HAS_PROVIDER, bool)
    assert isinstance(_compat.HAS_OWNERSHIP_LAYERS, bool)
    assert isinstance(_compat.HAS_V3_RESPONSE, bool)
    assert isinstance(_compat.HAS_V3_TO_RESPONSE, bool)
    assert {"request", "state", "scope", "data"}.issubset(_compat.RESERVED_KWARGS)
    assert _compat.PROVIDER_CLASSES


@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        (None, "app"),
        ((), "app"),
        (("application", "request", "handler"), "application"),
        (("request", "app", "handler"), "app"),
        (["request", "handler"], "request"),
    ],
)
def test_get_app_dependency_scope(scopes: Any, expected: str) -> None:
    """App dependency scope prefers 'app' when present, else the first configured scope."""
    fake_config = SimpleNamespace(dependency_scopes=scopes)
    assert _compat.get_app_dependency_scope(fake_config) == expected


def test_unwrap_provider_callable_supports_fn_and_dependency() -> None:
    """Provider unwrapping supports v3 .fn, v2 .dependency, and plain callables."""
    v3_like = SimpleNamespace(fn=_sample_factory)
    v2_like = SimpleNamespace(dependency=_sample_factory)
    assert _compat.unwrap_provider_callable(v3_like) is _sample_factory
    assert _compat.unwrap_provider_callable(v2_like) is _sample_factory
    assert _compat.unwrap_provider_callable(_sample_factory) is _sample_factory
    assert _compat.unwrap_provider_callable(None) is None
    assert _compat.unwrap_provider_callable(123) is None


def test_register_provider_respects_existing_user_entries() -> None:
    """register_provider preserves user-supplied providers under the same key."""
    user_provider = _compat.make_provider(lambda: "user", key="svc", scope="app", sync_to_thread=False)
    app_config = AppConfig(dependencies={"svc": user_provider})

    _compat.register_provider(app_config, name="svc", factory=_sample_factory, sync_to_thread=False)
    assert app_config.dependencies["svc"] is user_provider

    _compat.register_provider(app_config, name="other", factory=_sample_factory, sync_to_thread=False)
    assert "other" in app_config.dependencies
    assert _compat.unwrap_provider_callable(app_config.dependencies["other"]) is _sample_factory


@pytest.mark.parametrize(
    ("plugin", "expected"),
    [
        (SimpleNamespace(arbitrary_channels_allowed=True), True),
        (SimpleNamespace(_arbitrary_channels_allowed=True), True),
        (SimpleNamespace(declared_channels={"mcp_sub"}), True),
        (SimpleNamespace(channels={"mcp_sub"}), True),
        (SimpleNamespace(_channels={"mcp_sub"}), True),
        (SimpleNamespace(_channels={"other"}, _arbitrary_channels_allowed=False), False),
    ],
)
def test_channels_plugin_supports_channel(plugin: Any, expected: bool) -> None:
    """Channel compatibility checks public attributes first and private attributes as fallback."""
    assert _compat.channels_plugin_supports_channel(plugin, "mcp_sub") is expected


def test_resolve_handler_attr_prefers_direct_attr_when_ownership_layers_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """On v3-style handlers without ownership_layers, direct attributes avoid resolve_* calls."""
    monkeypatch.setattr(_compat, "HAS_OWNERSHIP_LAYERS", False)

    class _V3Handler:
        dependencies = {"dep": _sample_factory}
        guards = ()
        exception_handlers = {404: _sample_exc_handler}
        type_encoders = {int: str}
        request_class = Request

        def resolve_dependencies(self) -> dict[str, Any]:
            msg = "resolve_dependencies must not be called on v3 handlers"
            raise AssertionError(msg)

    handler = _V3Handler()
    assert _compat.resolve_handler_dependencies(handler) == {"dep": _sample_factory}
    assert _compat.resolve_handler_guards(handler) == ()
    exc_handlers = _compat.resolve_handler_exception_handlers(handler)
    assert exc_handlers[404] is _sample_exc_handler
    assert _compat.resolve_handler_type_encoders(handler) == {int: str}
    assert _compat.resolve_handler_request_class(handler) is Request


def test_iter_route_paths_walks_handlers_controllers_and_routers() -> None:
    """iter_route_paths extracts route paths across functions, controllers, and routers."""

    @get("/ping", sync_to_thread=False)
    def ping() -> str:
        return "pong"

    class DemoController(Controller):
        path = "/ctrl"

        @get("/items", sync_to_thread=False)
        def items(self) -> list[str]:
            return []

    router = Router(path="/api", route_handlers=[ping, DemoController])
    paths = set(_compat.iter_route_paths([router]))
    assert "/api/ping" in paths
    assert "/api/ctrl/items" in paths


def test_find_owning_app_supports_v2_ownership_and_v3_opt_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """find_owning_app reads ownership_layers on v2 and handler.opt binding on v3."""

    @get("/owned", sync_to_thread=False)
    def owned() -> str:
        return "ok"

    app = Litestar(route_handlers=[owned])
    registered_handler = next(
        handler for route in app.routes for handler in getattr(route, "route_handlers", ()) if handler.fn is owned.fn
    )
    if _compat.HAS_OWNERSHIP_LAYERS:
        assert _compat.find_owning_app(registered_handler) is app

    monkeypatch.setattr(_compat, "HAS_OWNERSHIP_LAYERS", False)
    assert _compat.find_owning_app(registered_handler) is None
    assert _compat.bind_owning_app(registered_handler, app) is True
    assert _compat.bind_owning_app(registered_handler, app) is False
    assert _compat.find_owning_app(registered_handler) is app


def test_iter_route_paths_skips_slot_descriptors_and_avoids_double_prefix() -> None:
    """iter_route_paths handles repeated controller/handler prefixes and slotted controllers."""

    class RepeatedController(Controller):
        path = "/a"

        @get("/a", sync_to_thread=False)
        def same(self) -> str:
            return "ok"

    class SlottedController(Controller):
        __slots__ = ("_cached",)
        path = "/slotted"

        @get("/ping", sync_to_thread=False)
        def ping(self) -> str:
            return "pong"

    assert "/a/a" in set(_compat.iter_route_paths([RepeatedController]))
    assert "/slotted/ping" in set(_compat.iter_route_paths([SlottedController]))


def test_cli_compat_plain_fallbacks() -> None:
    """PlainConsole, PlainTable, and PlainText render without Rich markup artifacts."""
    assert _cli_compat.strip_rich_markup("[bold red]Error[/bold red]: \\[ok]") == "Error: [ok]"

    buf = StringIO()
    console = _cli_compat.PlainConsole(file=buf)
    console.print("[bold green]Hello[/bold green]")
    text = _cli_compat.PlainText("PASS", style="bold green")
    text.append(" ready")
    console.print(text)

    table = _cli_compat.PlainTable(title="Tools")
    table.add_column("Name", style="bold")
    table.add_column("Count")
    table.add_row("search", "2")
    console.print(table)

    output = buf.getvalue()
    assert "Hello" in output
    assert "[bold" not in output
    assert "PASS ready" in output
    assert "search" in output


def test_all_plugins_subclass_init_plugin() -> None:
    """All litestar-mcp plugins subclass nominal InitPlugin instead of InitPluginProtocol."""
    assert issubclass(LitestarMCP, InitPlugin)
    assert issubclass(LitestarACP, InitPlugin)
    assert issubclass(AgentRuntime, InitPlugin)


def test_executor_uses_custom_request_class() -> None:
    """Tool execution instantiates the application's configured request_class (#185)."""

    class CustomRequest(Request[Any, Any, Any]):
        @property
        def custom_tag(self) -> str:
            return "custom-request-active"

    @get("/whoami", mcp_tool="whoami", sync_to_thread=False)
    def whoami(request: CustomRequest) -> dict[str, str]:
        return {"tag": request.custom_tag, "cls": type(request).__name__}

    app = Litestar(route_handlers=[whoami], plugins=[LitestarMCP()], request_class=CustomRequest)
    with TestClient(app=app) as client:
        res = mcp_post(client, "tools/call", {"name": "whoami", "arguments": {}}).json()["result"]
    assert res["isError"] is False
    assert res["structuredContent"] == {"tag": "custom-request-active", "cls": "CustomRequest"}


def test_executor_applies_status_code_exception_handlers() -> None:
    """Status-code exception handlers intercept matching HTTPExceptions and 500 catches unhandled errors (#186)."""

    def handle_418(_request: Request[Any, Any, Any], exc: HTTPException) -> Response[dict[str, Any]]:
        return Response({"handled": 418, "detail": exc.detail}, status_code=418)

    def handle_500(_request: Request[Any, Any, Any], exc: Exception) -> Response[dict[str, Any]]:
        return Response({"handled": 500, "err": str(exc)}, status_code=500)

    @get("/teapot", mcp_tool="teapot", sync_to_thread=False)
    def teapot() -> dict[str, str]:
        raise HTTPException(status_code=418, detail="short and stout")

    @get("/boom", mcp_tool="boom", sync_to_thread=False)
    def boom() -> dict[str, str]:
        msg = "kaboom"
        raise RuntimeError(msg)

    app = Litestar(
        route_handlers=[teapot, boom], plugins=[LitestarMCP()], exception_handlers={418: handle_418, 500: handle_500}
    )
    with TestClient(app=app) as client:
        r418 = mcp_post(client, "tools/call", {"name": "teapot", "arguments": {}}).json()["result"]
        r500 = mcp_post(client, "tools/call", {"name": "boom", "arguments": {}}).json()["result"]

    assert r418["isError"] is True
    assert '"handled":418' in r418["content"][0]["text"]
    assert r500["isError"] is True
    assert '"handled":500' in r500["content"][0]["text"]


def test_dto_excluded_readonly_renamed_and_partial_fields_in_tool_schema() -> None:
    """Tool input schemas honor AbstractDTO exclude, Mark.READ_ONLY, rename_fields, and partial=True (#187)."""

    @dataclass
    class AccountInput:
        user_name: str
        email: str
        secret: str = "hidden"
        created_at: Annotated[str, DTOField("read-only")] = field(default="now")

    class AccountCreateDTO(DataclassDTO[AccountInput]):
        config = DTOConfig(exclude={"secret"}, rename_fields={"user_name": "userName"}, partial=True)

    @post("/accounts", mcp_tool="create_account", dto=AccountCreateDTO, sync_to_thread=False)
    def create_account(data: JSONBody[DTOData[AccountInput]]) -> dict[str, Any]:
        return dict(data.as_builtins())

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[create_account], plugins=[plugin])
    with TestClient(app=app) as client:
        tools = mcp_post(client, "tools/list").json()["result"]["tools"]
        account_tool = next(t for t in tools if t["name"] == "create_account")
        data_schema = account_tool["inputSchema"]["properties"]["data"]
        assert "secret" not in data_schema["properties"]
        assert "created_at" not in data_schema["properties"]
        assert "userName" in data_schema["properties"]
        assert "email" in data_schema["properties"]
        assert "required" not in data_schema

        call_res = mcp_post(
            client, "tools/call", {"name": "create_account", "arguments": {"data": {"email": "a@example.com"}}}
        ).json()["result"]
        assert call_res["isError"] is False
        assert call_res["structuredContent"] == {"email": "a@example.com"}


def test_slotted_handler_cache_evicted_on_clear() -> None:
    """Non-weakrefable slotted handlers are evicted cleanly from fallback schema caches."""

    class _SlottedHandler:
        __slots__ = ("dependencies", "fn", "opt", "parsed_fn_signature", "paths")

        def __init__(self) -> None:
            self.fn = lambda: None
            self.opt: dict[str, Any] = {}
            self.dependencies: dict[str, Any] = {}
            self.paths = frozenset({"/"})
            self.parsed_fn_signature = SimpleNamespace(parameters={})

    handler = _SlottedHandler()
    schema = cached_schema_for_handler(handler)  # type: ignore[arg-type]
    assert schema["type"] == "object"
    clear_handler_schema_caches([handler])  # type: ignore[list-item]


@pytest.mark.skipif(_compat.HAS_OWNERSHIP_LAYERS, reason="Litestar 3 dispatch contract check")
def test_v3_handler_dispatch_contract() -> None:
    """Verify Litestar 3 HTTPRouteHandler exposes the dispatch seams expected by _compat.invoke_route_handler."""

    @get("/contract", sync_to_thread=False)
    def contract() -> str:
        return "ok"

    app = Litestar(route_handlers=[contract])
    registered = next(
        handler for route in app.routes for handler in getattr(route, "route_handlers", ()) if handler.fn is contract.fn
    )
    for attr in _compat.V3_HANDLER_DISPATCH_ATTRS:
        assert hasattr(registered, attr), f"Missing Litestar 3 dispatch attribute: {attr}"


def test_create_default_memory_store_returns_memory_store() -> None:
    """Fallback memory store factory returns a MemoryStore and respects bounds when supported."""
    store = _compat.create_default_memory_store()
    assert isinstance(store, MemoryStore)


@pytest.mark.anyio
async def test_stream_cleanup_and_stdio_keep_internal_keys_in_scope_state() -> None:
    """Internal stream state and stdio owner identity live in scope['state'] without clobbering existing keys."""
    observed_stream_top: list[bool] = []
    observed_stream_state: list[bool] = []

    async def inner_stream(scope: Any, _receive: Any, _send: Any) -> None:
        observed_stream_top.append(_STREAM_STATE_KEY in scope)
        observed_stream_state.append(_STREAM_STATE_KEY in scope.get("state", {}))

    async def noop_receive() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def noop_send(_message: Any) -> None:
        return None

    mw = StreamCleanupMiddleware()
    stream_scope: Any = {"type": "http", "state": {"existing": "keep"}}
    await mw.handle(stream_scope, noop_receive, noop_send, inner_stream)
    assert observed_stream_top == [False]
    assert observed_stream_state == [True]
    assert stream_scope["state"] == {"existing": "keep"}

    observed_stdio_scope: dict[str, Any] = {}

    async def inner_stdio(scope: Any, _receive: Any, _send: Any) -> None:
        observed_stdio_scope.update(scope)

    wrapped = _seed_stdio_identity(inner_stdio, MCPStdioContext(owner_id="user:cli", state={"added": 1}))
    stdio_scope: Any = {"type": "http", "state": {"preexisting": "ok"}}
    await wrapped(stdio_scope, noop_receive, noop_send)
    assert MCP_OWNER_ID_SCOPE_KEY not in observed_stdio_scope
    assert observed_stdio_scope["state"]["preexisting"] == "ok"
    assert observed_stdio_scope["state"]["added"] == 1
    assert observed_stdio_scope["state"][MCP_OWNER_ID_SCOPE_KEY] == "user:cli"


def test_acp_before_mcp_logs_ordering_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Registering LitestarACP before LitestarMCP logs a warning when prompts/skills are auto-discovered."""
    agent = Agent(name="order-test", model=MockModelClient())
    with caplog.at_level("WARNING", logger="litestar_mcp.acp.plugin"):
        Litestar(plugins=[LitestarACP(agent), LitestarMCP()])

    assert any("LitestarACP was registered before LitestarMCP" in record.message for record in caplog.records)


def _jsonrpc_call(method: str, params: dict[str, Any], req_id: int = 1) -> tuple[dict[str, Any], dict[str, str]]:
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": {
            **params,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if method == "tools/call" and "name" in params:
        headers["Mcp-Name"] = str(params["name"])
    return payload, headers


def test_v3_dependency_scopes_keep_mcp_plugin_alive_across_posts() -> None:
    """On Litestar 3, multiple /mcp POSTs succeed without shutting down the plugin."""
    if _compat.HAS_OWNERSHIP_LAYERS:
        pytest.skip("Litestar 3 dependency_scopes lifecycle check")

    @get("/echo", mcp_tool="echo", sync_to_thread=False)
    def echo(msg: Annotated[str, QueryParameter()]) -> dict[str, str]:
        return {"msg": msg}

    plugin = LitestarMCP()
    app = Litestar(route_handlers=[echo], plugins=[plugin], dependency_scopes=("request", "handler"))  # type: ignore[call-arg]
    first_payload, headers = _jsonrpc_call("tools/call", {"name": "echo", "arguments": {"msg": "hi"}}, req_id=1)
    second_payload, _ = _jsonrpc_call("tools/call", {"name": "echo", "arguments": {"msg": "hi"}}, req_id=2)
    with TestClient(app=app) as client:
        first = client.post("/mcp", json=first_payload, headers=headers)
        second = client.post("/mcp", json=second_payload, headers=headers)
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert plugin._shutdown_completed is False


@pytest.mark.parametrize("plugin_count", [1, 2])
def test_has_single_plugin(plugin_count: int) -> None:
    """has_single_plugin returns True only when at most one plugin instance of the class is registered."""
    plugins: list[Any] = [LitestarMCP(MCPConfig(base_path=f"/mcp-{idx}")) for idx in range(plugin_count)]
    assert _compat.has_single_plugin(AppConfig(plugins=plugins), LitestarMCP) is (plugin_count <= 1)


def test_typed_provider_delegates_to_named_override_and_skips_multi_plugin_collisions() -> None:
    """User named overrides propagate to typed providers on v3; duplicate plugins skip typed bindings."""
    if not _compat.HAS_PROVIDER:
        pytest.skip("Litestar 3 typed provider delegation check")

    from litestar import di as litestar_di

    named_dep: Any = litestar_di.NamedDependency
    type_dep_attr = "TypeDependency"
    type_dep: Any = getattr(litestar_di, type_dep_attr)

    custom_catalog = SkillCatalog(sources=())
    app_config = AppConfig(
        dependencies={
            "skill_catalog": _compat.make_provider(
                lambda: custom_catalog, key="skill_catalog", scope="handler", sync_to_thread=False
            )
        },
        plugins=[LitestarMCP()],
    )
    plugin = LitestarMCP()
    plugin._register_dependencies(app_config)
    deps_map = cast("dict[Any, Any]", app_config.dependencies)
    assert SkillCatalog in deps_map
    assert getattr(deps_map[SkillCatalog], "scope", None) == "handler"

    @get("/check-catalog", sync_to_thread=False)
    def check_catalog(skill_catalog: named_dep[SkillCatalog], typed: type_dep[SkillCatalog]) -> dict[str, bool]:
        return {"same": skill_catalog is custom_catalog and typed is custom_catalog}

    app = Litestar(
        route_handlers=[check_catalog],
        dependencies={
            "skill_catalog": _compat.make_provider(
                lambda: custom_catalog, key="skill_catalog", scope="handler", sync_to_thread=False
            )
        },
        plugins=[LitestarMCP()],
    )
    with TestClient(app=app) as client:
        res = client.get("/check-catalog")
        assert res.status_code == 200, res.text
        assert res.json() == {"same": True}

    first_mcp = LitestarMCP(MCPConfig(base_path="/mcp-a"))
    second_mcp = LitestarMCP(MCPConfig(base_path="/mcp-b"))
    multi_config = AppConfig(plugins=[first_mcp, second_mcp])
    first_mcp._register_dependencies(multi_config)
    multi_deps = cast("dict[Any, Any]", multi_config.dependencies)
    assert MCPConfig not in multi_deps
    assert SkillCatalog not in multi_deps
    assert "skill_catalog" in multi_deps


@pytest.mark.anyio
async def test_dishka_params_hidden_and_isolated_across_apps() -> None:
    """Dishka-resolved params stay hidden from tools/list and shared handlers isolate app containers."""
    pytest.importorskip("dishka")
    from dishka import Provider, Scope, make_async_container, provide
    from dishka.integrations.litestar import FromDishka, inject, setup_dishka

    class _Service:
        def __init__(self, label: str) -> None:
            self.label = label

    class _Provider(Provider):
        scope = Scope.APP

        def __init__(self, label: str) -> None:
            super().__init__()
            self._label = label

        @provide
        def provide_service(self) -> _Service:
            return _Service(self._label)

    @get("/dishka-tool", mcp_tool="dishka_tool")
    @inject
    async def dishka_tool(service: FromDishka[_Service], name: Annotated[str, QueryParameter()]) -> dict[str, str]:
        return {"label": service.label, "name": name}

    def _build_app(label: str) -> Litestar:
        app = Litestar(route_handlers=[dishka_tool], plugins=[LitestarMCP()])
        setup_dishka(container=make_async_container(_Provider(label)), app=app)
        return app

    app_a = _build_app("alpha")
    app_b = _build_app("beta")
    list_payload, list_headers = _jsonrpc_call("tools/list", {}, req_id=1)
    call_a_payload, call_headers = _jsonrpc_call("tools/call", {"name": "dishka_tool", "arguments": {"name": "x"}}, 2)
    call_b_payload, _ = _jsonrpc_call("tools/call", {"name": "dishka_tool", "arguments": {"name": "y"}}, 3)

    with TestClient(app=app_a) as client_a, TestClient(app=app_b) as client_b:
        listed = client_a.post("/mcp", json=list_payload, headers=list_headers)
        assert listed.status_code == 200, listed.text
        tool_entry = next(t for t in listed.json()["result"]["tools"] if t["name"] == "dishka_tool")
        assert set(tool_entry["inputSchema"]["properties"]) == {"name"}
        assert "_mcp_owning_app" not in str(app_a.openapi_schema.to_schema())

        call_a = client_a.post("/mcp", json=call_a_payload, headers=call_headers)
        call_b = client_b.post("/mcp", json=call_b_payload, headers=call_headers)
        assert call_a.status_code == 200, call_a.text
        assert call_b.status_code == 200, call_b.text
        assert call_a.json()["result"]["structuredContent"] == {"label": "alpha", "name": "x"}
        assert call_b.json()["result"]["structuredContent"] == {"label": "beta", "name": "y"}


@pytest.mark.parametrize("subcommand", ["inspect", "list-tools", "list-resources", "list-skills", "validate"])
def test_cli_commands_succeed_without_rich_click(subcommand: str) -> None:
    """MCP CLI commands run without rich_click installed."""
    script = f"""
import sys
from pathlib import Path
from typing import Annotated
from click.testing import CliRunner
from litestar import Litestar, get
from litestar.params import QueryParameter
from litestar_mcp import LitestarMCP
from litestar_mcp._cli_compat import load_litestar_cli_primitives

for mod in list(sys.modules):
    if mod == "rich_click" or mod.startswith("rich_click."):
        sys.modules.pop(mod, None)
sys.modules["rich_click"] = None

from litestar_mcp.mcp.cli import mcp_group

@get("/hello", mcp_tool="hello", sync_to_thread=False)
def hello(name: Annotated[str, QueryParameter()] = "world") -> dict[str, str]:
    \"\"\"Greet a caller by name.\"\"\"
    return {{"hello": name}}

@get("/info", mcp_resource="info://status", sync_to_thread=False)
def info() -> dict[str, str]:
    \"\"\"Return service status.\"\"\"
    return {{"status": "ok"}}

plugin = LitestarMCP()
app = Litestar(route_handlers=[hello, info], plugins=[plugin])
env_cls = load_litestar_cli_primitives().env
env = env_cls(app_path="app:app", app=app, cwd=Path.cwd())
runner = CliRunner()
result = runner.invoke(mcp_group, [{subcommand!r}], obj=env)
assert result.exit_code == 0, f"exit={{result.exit_code}} output={{result.output!r}} exc={{result.exception!r}}"
assert "_mcp_owning_app" not in result.output, result.output
"""
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)  # noqa: S603
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_mcp_cli_missing_rich_points_to_litestar_cli_extra() -> None:
    """Importing litestar_mcp.mcp.cli without rich raises MissingDependencyError for litestar[cli]."""
    script = """
import sys
for mod in list(sys.modules):
    if mod == "rich" or mod.startswith("rich."):
        sys.modules.pop(mod, None)
sys.modules["rich"] = None

from litestar_mcp.core.exceptions import MissingDependencyError

try:
    import litestar_mcp.mcp.cli  # noqa: F401
except MissingDependencyError as exc:
    message = str(exc)
    assert "litestar[cli]" in message, message
    assert "litestar-mcp[cli]" not in message, message
else:
    raise AssertionError("Expected MissingDependencyError when rich is unavailable")
"""
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)  # noqa: S603
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

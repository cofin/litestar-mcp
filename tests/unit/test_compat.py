"""Unit tests for Litestar 2/3 feature-detected compatibility helpers."""

from dataclasses import dataclass, field
from io import StringIO
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
from litestar import Controller, Litestar, Request, Response, Router, get, post
from litestar.config.app import AppConfig
from litestar.dto import DataclassDTO, DTOConfig, DTOData, DTOField
from litestar.exceptions import HTTPException
from litestar.params import JSONBody
from litestar.plugins import InitPlugin
from litestar.stores.memory import MemoryStore
from litestar.testing import TestClient

from litestar_mcp import _cli_compat, _compat
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.agent import Agent, MockModelClient
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.core._streaming import _STREAM_STATE_KEY, StreamCleanupMiddleware
from litestar_mcp.core.schema_builder import cached_schema_for_handler, clear_handler_schema_caches
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.routes import MCP_OWNER_ID_SCOPE_KEY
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
        (["request", "handler"], "request"),
    ],
)
def test_get_app_dependency_scope(scopes: Any, expected: str) -> None:
    """App dependency scope prefers the first configured scope and falls back to 'app'."""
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


def test_find_owning_app_returns_none_when_ownership_layers_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """find_owning_app yields the owning Litestar app on v2 and None on v3."""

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


def test_cli_compat_plain_fallbacks() -> None:
    """PlainConsole, PlainTable, PlainText, and PlainJSON render without Rich markup artifacts."""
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

    payload = _cli_compat.PlainJSON.from_data({"ok": True}, indent=2)
    console.print(payload)

    output = buf.getvalue()
    assert "Hello" in output
    assert "[bold" not in output
    assert "PASS ready" in output
    assert "search" in output
    assert '"ok": true' in output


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
        route_handlers=[teapot, boom],
        plugins=[LitestarMCP()],
        exception_handlers={418: handle_418, 500: handle_500},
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
        config = DTOConfig(
            exclude={"secret"},
            rename_fields={"user_name": "userName"},
            partial=True,
        )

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
            client,
            "tools/call",
            {"name": "create_account", "arguments": {"data": {"email": "a@example.com"}}},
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

    wrapped = _seed_stdio_identity(
        inner_stdio,
        MCPStdioContext(owner_id="user:cli", state={"added": 1}),
    )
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

"""Ch2 red-phase tests: MCP executor on Litestar's native dispatch pipeline.

These tests describe the Ch2 contract:

- Tool authors write normal Litestar handlers. Path params, query kwargs,
  ``data: StructT``, ``request: Request``, ``state: State``, ``Provide(...)``
  dependencies, and Dishka ``FromDishka[T]`` all work through the framework's
  own pipeline — no MCP-specific dependency plumbing.
- In HTTP mode the executor inherits middleware-populated state from the
  inbound ``/mcp`` request (so auth middleware and Dishka's request-container
  middleware flow through).
- In stdio mode the executor synthesizes a request and opens a child Dishka
  container when the app has one.
- Guards run in both modes against the dispatch request (Ch2 supersedes Ch1's
  stdio-skip).

Tests are expected to fail against the current executor. Phase 2 makes them
pass.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Annotated, Any

import msgspec
import pytest
from dishka import Provider, Scope, make_async_container, provide
from dishka.integrations.litestar import FromDishka, inject, setup_dishka
from litestar import Controller, Litestar, Response, delete, get, post
from litestar.di import NamedDependency
from litestar.exceptions import NotAuthorizedException
from litestar.params import FromPath, FromQuery, JSONBody, QueryParameter
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_503_SERVICE_UNAVAILABLE,
)
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, _compat, tool
from litestar_mcp.mcp.executor import MCPToolErrorResult, execute_tool
from tests.unit.conftest import get_handler_from_app, mcp_post

if TYPE_CHECKING:
    from litestar import Request
    from litestar.connection import ASGIConnection
    from litestar.datastructures import State
    from litestar.handlers.base import BaseRouteHandler

pytestmark = pytest.mark.unit


# --- JSON-RPC helpers -------------------------------------------------------


def _rpc(client: "TestClient[Any]", method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
    data: dict[str, Any] = mcp_post(client, method, params).json()
    return data


def _call_tool(client: "TestClient[Any]", name: "str", arguments: "dict[str, Any]") -> "dict[str, Any]":
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments})


# --- Shared test types ------------------------------------------------------


class NoteInput(msgspec.Struct):
    title: "str"
    body: "str"


class UpdateInput(msgspec.Struct):
    body: "str"


def test_typed_tool_json_feeds_overlapping_provider_fields_per_registration() -> None:
    lifecycle: list[str] = []

    async def first(locale: Annotated[str, QueryParameter(name="lang")], prefix: FromQuery[str]) -> AsyncIterator[str]:
        lifecycle.append("entered")
        try:
            yield f"{prefix}/{locale}"
        finally:
            lifecycle.append("closed")

    async def second(suffix: FromQuery[str]) -> str:
        return suffix

    @tool
    async def localize(
        language: Annotated[str, QueryParameter(name="lang")],
        values: list[dict[str, str]],
        translation: NamedDependency[str],
    ) -> dict[str, Any]:
        return {"result": [language, values[0]["message"], translation]}

    first_plugin, second_plugin = LitestarMCP(), LitestarMCP()
    first_plugin.register_tool(
        localize,
        dependencies={"translation": _compat.make_provider(first, key="translation", scope="handler")},
    )
    first_app = Litestar(plugins=[first_plugin])
    second_plugin.register_tool(
        localize,
        dependencies={"translation": _compat.make_provider(second, key="translation", scope="handler")},
    )
    second_app = Litestar(plugins=[second_plugin])
    inputs = {"lang": "en", "values": [{"message": "hello"}]}

    with TestClient(app=first_app) as client:
        schema = _rpc(client, "tools/list")["result"]["tools"][0]["inputSchema"]
        assert set(schema["properties"]) == {"lang", "values", "prefix"}
        assert schema["required"].count("lang") == 1
        denied = _call_tool(client, "localize", {**inputs, "prefix": "one", "translation": "injected"})
        assert denied["result"]["isError"] is True
        missing = _call_tool(client, "localize", {"values": [{"message": "hello"}], "prefix": "one"})["result"]
        assert missing["isError"] is True
        assert msgspec.json.decode(missing["content"][0]["text"])["errors"] == [
            {"path": "/arguments/lang", "message": "Missing required argument"}
        ]
        assert lifecycle == []
        result = _call_tool(client, "localize", {**inputs, "prefix": "one"})["result"]
        assert result["structuredContent"] == {"result": ["en", "hello", "one/en"]}

    assert lifecycle == ["entered", "closed"]
    with TestClient(app=second_app) as client:
        schema = _rpc(client, "tools/list")["result"]["tools"][0]["inputSchema"]
        assert set(schema["properties"]) == {"lang", "values", "suffix"}
        result = _call_tool(client, "localize", {**inputs, "suffix": "two"})["result"]
        assert result["structuredContent"] == {"result": ["en", "hello", "two"]}


# --- Data / signature-model path -------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    (
        pytest.param({"title": "T", "body": "B"}, id="expanded-data"),
        pytest.param({"data": {"title": "T", "body": "B"}}, id="wrapped-data"),
    ),
)
def test_data_param_accepts_mcp_argument_shapes(arguments: "dict[str, Any]") -> "None":
    """Handler declaring ``data: StructT`` receives a parsed msgspec struct."""

    @post("/notes", opt={"mcp_tool": "create_note"}, sync_to_thread=False)
    def create_note(data: "JSONBody[NoteInput]") -> "dict[str, str]":
        assert isinstance(data, NoteInput)
        return {"title": data.title, "body": data.body}

    app = Litestar(route_handlers=[create_note], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "create_note", arguments)

    assert resp["result"]["isError"] is False
    payload = resp["result"]["content"][0]
    assert '"title":"T"' in payload["text"]


def test_request_body_serialization_uses_route_type_encoders() -> "None":
    """Synthesized request bodies use Litestar's handler serializer."""

    class WorkspaceId:
        def __init__(self, value: "str") -> "None":
            self.value = value

    @post(
        "/encoded",
        opt={"mcp_tool": "encoded_body"},
        sync_to_thread=False,
        type_encoders={WorkspaceId: lambda value: value.value},
    )
    def encoded_body(data: "JSONBody[dict[str, Any]]") -> "dict[str, Any]":
        return data

    app = Litestar(route_handlers=[encoded_body], plugins=[LitestarMCP()])
    handler = get_handler_from_app(app, "/encoded", "POST")

    result = asyncio.run(
        execute_tool(
            handler,
            app,
            {"data": {"workspace_id": WorkspaceId("6bc9e12e")}},
            request=None,
        )
    )

    assert result["workspace_id"] == "6bc9e12e"


def test_path_param_routes_through_scope() -> "None":
    """Handler with a path-param kwarg receives it from ``tool_args``.

    `@delete("/notes/{note_id:str}")` + `arguments={"note_id": "abc"}` lands
    with ``note_id="abc"`` via normal path-param parsing.
    """

    @delete(
        "/notes/{note_id:str}",
        status_code=HTTP_200_OK,
        opt={"mcp_tool": "delete_note"},
        sync_to_thread=False,
    )
    def delete_note(note_id: "FromPath[str]") -> "dict[str, str]":
        return {"id": note_id}

    app = Litestar(route_handlers=[delete_note], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "delete_note", {"note_id": "abc"})

    assert resp["result"]["isError"] is False
    assert '"id":"abc"' in resp["result"]["content"][0]["text"]


def test_controller_path_param_routes_through_scope() -> "None":
    """Controller-owned handlers support native path-parameter dispatch."""

    class NotesController(Controller):
        path = "/notes"

        @get("/{note_id:int}", mcp_tool="get_note", sync_to_thread=False)
        def get_note(self, note_id: "FromPath[int]") -> "dict[str, int]":
            return {"id": note_id}

    app = Litestar(route_handlers=[NotesController], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "get_note", {"note_id": 7})

    assert resp["result"]["isError"] is False
    assert '"id":7' in resp["result"]["content"][0]["text"]


def test_controller_invalid_path_param_fails() -> "None":
    """Controller path parameters retain Litestar's normal coercion errors."""

    class NotesController(Controller):
        path = "/notes"

        @get("/{note_id:int}", mcp_tool="get_note", sync_to_thread=False)
        def get_note(self, note_id: "FromPath[int]") -> "dict[str, int]":
            return {"id": note_id}

    app = Litestar(route_handlers=[NotesController], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "get_note", {"note_id": "invalid"})

    assert resp["result"]["isError"] is True


def test_omitted_optional_data_uses_handler_default() -> "None":
    """An omitted MCP body is omitted from handler kwargs as it is in HTTP dispatch."""

    @post("/optional", mcp_tool="optional_body", sync_to_thread=False)
    def optional_body(data: "JSONBody[Any]" = "declared-default") -> "dict[str, Any]":
        return {"received": data}

    app = Litestar(route_handlers=[optional_body], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "optional_body", {})

    assert resp["result"]["isError"] is False
    assert '"received":"declared-default"' in resp["result"]["content"][0]["text"]


@pytest.mark.parametrize(
    "explicit_body",
    (
        pytest.param({}, id="object"),
        pytest.param(None, id="null"),
        pytest.param(False, id="false"),
        pytest.param(0, id="zero"),
        pytest.param("", id="string"),
        pytest.param([], id="array"),
    ),
)
def test_explicit_falsey_data_is_not_omitted(explicit_body: "Any") -> "None":
    """Every explicit JSON body value remains distinct from an omitted body."""

    @post("/optional", mcp_tool="optional_body", sync_to_thread=False)
    def optional_body(data: "JSONBody[Any]" = "declared-default") -> "dict[str, Any]":
        return {"received": data}

    app = Litestar(route_handlers=[optional_body], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "optional_body", {"data": explicit_body})

    assert resp["result"]["isError"] is False
    assert msgspec.json.decode(resp["result"]["content"][0]["text"])["received"] == explicit_body


def test_omitted_required_data_fails() -> "None":
    """Omitting a required body still produces a normal validation failure."""

    @post("/required", mcp_tool="required_body", sync_to_thread=False)
    def required_body(data: "JSONBody[dict[str, str]]") -> "dict[str, str]":
        return data

    app = Litestar(route_handlers=[required_body], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "required_body", {})

    assert resp["result"]["isError"] is True


def test_query_param_routes_through_scope() -> "None":
    """Plain scalar kwargs (non-path, non-data) survive native dispatch.

    Today's executor treats them as query params and raises
    ``Missing required query parameter``. After Ch2 they get routed via
    a synthesized query_string in the dispatch scope.
    """

    @get("/search", opt={"mcp_tool": "search_notes"}, sync_to_thread=False)
    def search(q: "FromQuery[str]", limit: "FromQuery[int]" = 10) -> "dict[str, object]":
        return {"q": q, "limit": limit}

    app = Litestar(route_handlers=[search], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "search_notes", {"q": "hello", "limit": 5})

    assert resp["result"]["isError"] is False
    text = resp["result"]["content"][0]["text"]
    assert '"q":"hello"' in text
    assert '"limit":5' in text


def test_mixed_path_data_and_query_params() -> "None":
    """Path param + ``data`` struct + scalar kwarg all populate from one tool_args."""

    @post(
        "/notes/{note_id:str}",
        opt={"mcp_tool": "update_note"},
        sync_to_thread=False,
    )
    def update_note(
        note_id: "FromPath[str]", data: "JSONBody[UpdateInput]", notify: "FromQuery[bool]" = False
    ) -> "dict[str, object]":
        return {"id": note_id, "body": data.body, "notify": notify}

    app = Litestar(route_handlers=[update_note], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(
            client,
            "update_note",
            {"note_id": "abc", "body": "updated", "notify": True},
        )

    assert resp["result"]["isError"] is False
    text = resp["result"]["content"][0]["text"]
    assert '"id":"abc"' in text
    assert '"body":"updated"' in text
    assert '"notify":true' in text


def test_dto_validation_error_surfaces_cleanly() -> "None":
    """Malformed payload → MCP tool-error carrying the framework validation message."""

    @post("/notes", opt={"mcp_tool": "create_note"}, sync_to_thread=False)
    def create_note(data: "JSONBody[NoteInput]") -> "dict[str, str]":
        return {"title": data.title}

    app = Litestar(route_handlers=[create_note], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "create_note", {"title": "no body key"})

    assert resp["result"]["isError"] is True


# --- Live-request passthrough -----------------------------------------------


def test_request_param_receives_dispatch_request() -> "None":
    """Handler taking ``request: Request`` sees a Request shaped for its route."""

    @get("/ping", opt={"mcp_tool": "ping"}, sync_to_thread=False)
    def ping(request: "Request[Any, Any, Any]") -> "dict[str, str]":
        return {"method": request.method, "path": request.url.path}

    app = Litestar(route_handlers=[ping], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "ping", {})

    assert resp["result"]["isError"] is False
    text = resp["result"]["content"][0]["text"]
    assert '"method":"GET"' in text
    assert '"path":"/ping"' in text


def test_inbound_request_state_passes_through() -> "None":
    """Middleware-populated state on the inbound /mcp request flows into the handler.

    Seed ``app.state`` with a sentinel; handler reads it via ``state: State``.
    Under Ch2, any state a middleware writes to ``request.state`` (Dishka's
    container, auth's user, etc.) also flows through — we pin the app-state
    path here because it's the simplest case to set up without a middleware.
    """

    @get("/state", opt={"mcp_tool": "read_state"}, sync_to_thread=False)
    def read_state(state: "State") -> "dict[str, object]":
        return {"seeded": state.seeded}

    app = Litestar(route_handlers=[read_state], plugins=[LitestarMCP()])
    app.state.seeded = "sentinel-123"

    with TestClient(app=app) as client:
        resp = _call_tool(client, "read_state", {})

    assert resp["result"]["isError"] is False
    assert '"seeded":"sentinel-123"' in resp["result"]["content"][0]["text"]


def test_request_scope_dependency_resolves_natively() -> "None":
    """A ``Provide(...)`` that itself depends on ``request: Request`` works."""

    async def make_greeting(request: "Request[Any, Any, Any]") -> "str":
        return f"hello from {request.url.path}"

    @get(
        "/greet",
        opt={"mcp_tool": "greet"},
        dependencies={"greeting": _compat.make_provider(make_greeting, key="greeting", scope="handler")},
        sync_to_thread=False,
    )
    def greet(greeting: "NamedDependency[str]") -> "dict[str, str]":
        return {"greeting": greeting}

    app = Litestar(route_handlers=[greet], plugins=[LitestarMCP()])

    with TestClient(app=app) as client:
        resp = _call_tool(client, "greet", {})

    assert resp["result"]["isError"] is False
    assert '"greeting":"hello from /greet"' in resp["result"]["content"][0]["text"]


# --- Dishka integration -----------------------------------------------------


class _Service:
    def __init__(self, token: "str") -> "None":
        self.token = token


class _ServiceProvider(Provider):
    scope = Scope.REQUEST

    @provide
    def service(self) -> "_Service":
        return _Service(token=str(uuid.uuid4()))


def _build_dishka_app() -> "Litestar":
    app = Litestar(route_handlers=[_get_service], plugins=[LitestarMCP()])
    container = make_async_container(_ServiceProvider())
    setup_dishka(container=container, app=app)
    return app


@get("/svc", opt={"mcp_tool": "get_service"})
@inject
async def _get_service(service: "FromDishka[_Service]") -> "dict[str, str]":
    return {"token": service.token}


class _Resource:
    pass


_CLEANUP_LOG: "list[bool]" = []


class _InstrumentedProvider(Provider):
    scope = Scope.REQUEST

    @provide
    async def resource(self) -> "AsyncIterator[_Resource]":
        try:
            yield _Resource()
        finally:
            _CLEANUP_LOG.append(True)


@get("/res", opt={"mcp_tool": "use_res"})
@inject
async def _use_resource(res: "FromDishka[_Resource]") -> "dict[str, str]":
    return {"ok": "yes"}


def test_fromdishka_resolves_without_mcp_hook() -> "None":
    """HTTP mode: ``@inject`` + ``FromDishka[T]`` resolves with no MCP plumbing."""
    app = _build_dishka_app()

    with TestClient(app=app) as client:
        r1 = _call_tool(client, "get_service", {})
        r2 = _call_tool(client, "get_service", {})

    assert r1["result"]["isError"] is False
    assert r2["result"]["isError"] is False
    t1 = r1["result"]["content"][0]["text"]
    t2 = r2["result"]["content"][0]["text"]
    # Different request-scoped containers → different uuid tokens.
    assert t1 != t2


# --- Stdio-mode contract ----------------------------------------------------


def test_stdio_mode_synthesizes_request() -> "None":
    """Direct ``execute_tool(..., request=None)`` builds a Request and hands it to the handler."""
    seen: dict[str, Any] = {}

    @get("/probe", opt={"mcp_tool": "probe"}, sync_to_thread=False)
    def probe(request: "Request[Any, Any, Any]") -> "dict[str, str]":
        seen["method"] = request.method
        seen["path"] = request.url.path
        return {"ok": "yes"}

    app = Litestar(route_handlers=[probe], plugins=[LitestarMCP()])
    handler = get_handler_from_app(app, "/probe")

    result = asyncio.run(execute_tool(handler, app, {}, request=None))

    assert result == {"ok": "yes"}
    assert seen["method"] == "GET"
    assert seen["path"] == "/probe"


def test_guards_run_in_stdio_mode() -> "None":
    """Ch2 supersedes Ch1's stdio-skip: guards always run against the dispatch request."""
    denied_msg = "stdio should enforce"

    def deny(_c: "ASGIConnection[Any, Any, Any, Any]", _h: "BaseRouteHandler") -> "None":
        raise NotAuthorizedException(denied_msg)

    @get("/x", guards=[deny], opt={"mcp_tool": "x"}, sync_to_thread=False)
    def tool() -> "dict[str, str]":
        return {"ok": "yes"}

    app = Litestar(route_handlers=[tool], plugins=[LitestarMCP()])
    handler = get_handler_from_app(app, "/x")

    with pytest.raises(NotAuthorizedException, match=denied_msg):
        asyncio.run(execute_tool(handler, app, {}, request=None))


# --- MCPToolErrorResult.status_code capture ---------------------------------


@pytest.mark.parametrize(
    ("status_code", "expected_is_client_error"),
    (
        pytest.param(HTTP_422_UNPROCESSABLE_ENTITY, True, id="4xx"),
        pytest.param(HTTP_503_SERVICE_UNAVAILABLE, False, id="5xx"),
    ),
)
def test_execute_tool_captures_handler_status_code(
    status_code: "int",
    expected_is_client_error: "bool",
) -> "None":
    """Regression sentinel for the executor refactor in PR #46.

    ``MCPToolErrorResult.status_code`` is the load-bearing field that the
    prompt path (``routes.py:701``) inspects to choose between
    ``INVALID_PARAMS`` and ``INTERNAL_ERROR``. Tools collapse 4xx/5xx to
    ``isError=True`` so they don't exercise the field directly — without
    this test, only the prompt path would catch a regression in
    ``_capture_asgi_response`` status capture.
    """

    @get("/status", opt={"mcp_tool": "status_code"}, sync_to_thread=False)
    def status() -> "Response[dict[str, str]]":
        return Response(content={"error": "nope"}, status_code=status_code)

    app = Litestar(route_handlers=[status], plugins=[LitestarMCP()])
    handler = get_handler_from_app(app, "/status")

    with pytest.raises(MCPToolErrorResult) as excinfo:
        asyncio.run(execute_tool(handler, app, {}, request=None))

    assert excinfo.value.status_code == status_code
    assert excinfo.value.is_client_error is expected_is_client_error

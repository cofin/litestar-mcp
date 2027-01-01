"""Integration tests for opt-in ACP Streamable HTTP routes and LitestarACP wiring."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from litestar import Litestar
from litestar.connection import ASGIConnection
from litestar.datastructures import Headers
from litestar.exceptions import PermissionDeniedException
from litestar.handlers import BaseRouteHandler
from litestar.middleware import ASGIMiddleware
from litestar.testing import AsyncTestClient, create_test_client
from litestar.types import ASGIApp, Receive, Scope, Send

from litestar_mcp.acp import ACPConfig, LitestarACP
from litestar_mcp.acp.http_transport import ACP_CONNECTION_ID_HEADER, ACP_SESSION_ID_HEADER
from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, PARSE_ERROR
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import tool
from litestar_mcp.mcp.stdio import ASGIStreamingTransport


class _HeaderUserAuthMiddleware(ASGIMiddleware):
    """Test authentication middleware binding request user from `X-Test-User` header."""

    async def handle(self, scope: Scope, receive: Receive, send: Send, next_app: ASGIApp) -> None:
        user_id = Headers.from_scope(scope).get("x-test-user") or "anonymous"
        scope["user"] = {"id": user_id}
        scope["auth"] = "test-token-placeholder"
        await next_app(scope, receive, send)


def _rejecting_guard(connection: ASGIConnection[Any, Any, Any, Any], handler: BaseRouteHandler) -> None:
    """Litestar guard denying all access with 403 Forbidden."""
    del connection, handler
    raise PermissionDeniedException


def _build_plugin(
    config: ACPConfig | None = None,
    *,
    responses: list[list[ModelDelta]] | None = None,
) -> LitestarACP:
    """Construct a `LitestarACP` plugin backed by a deterministic `MockModelClient`."""
    default_responses = responses or [
        [ModelDelta(event_type="delta", text="Hello "), ModelDelta(event_type="delta", text="HTTP ACP")]
    ]
    model = MockModelClient(responses=default_responses)
    agent = Agent(name="assistant", instructions="Be concise.")
    return LitestarACP(agent, config=config, default_model=model)


def _parse_sse_data_events(raw_text: str) -> list[dict[str, Any]]:
    """Parse `data:` JSON frames from an SSE response body."""
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            payload_str = line[len("data:") :].strip()
            if payload_str:
                parsed = decode_json(payload_str)
                if isinstance(parsed, dict):
                    events.append(parsed)
    return events


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_acp_http_routes_disabled_by_default_while_websocket_stays_active(method: str) -> None:
    """ACPConfig.enable_http_transport=False does not mount HTTP routes while WebSocket /acp works."""
    plugin = _build_plugin(ACPConfig(path="/acp"))
    assert plugin.config.enable_http_transport is False

    with create_test_client(route_handlers=[], plugins=[plugin]) as client:
        assert plugin.http_connection_manager is None
        resp = client.request(method, "/acp", headers={"Accept": "text/event-stream"})
        assert resp.status_code in {404, 405}

        with client.websocket_connect("/acp") as ws:
            ws.send_text(
                encode_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": 1, "clientCapabilities": {}},
                    }
                ).decode("utf-8")
            )
            init_resp = decode_json(ws.receive_text())
            assert init_resp["id"] == 1
            assert init_resp["result"]["protocolVersion"] == 1


@pytest.mark.asyncio
async def test_acp_http_end_to_end_sse_prompt_and_delete() -> None:
    """Streamable HTTP completes initialize, session/new, GET SSE updates during prompt, and DELETE close."""
    plugin = _build_plugin(ACPConfig(path="/acp", enable_http_transport=True))
    app = Litestar(route_handlers=[], plugins=[plugin])

    async with (
        app.lifespan(),
        httpx2.AsyncClient(transport=ASGIStreamingTransport(app), base_url="http://testserver.local") as client,
    ):
        assert plugin.http_connection_manager is not None
        init_resp = await client.post(
            "/acp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
        )
        assert init_resp.status_code == 200
        conn_id = init_resp.headers.get(ACP_CONNECTION_ID_HEADER)
        assert isinstance(conn_id, str)
        assert conn_id
        assert init_resp.json()["result"]["protocolVersion"] == 1

        new_resp = await client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/workspace"}},
        )
        assert new_resp.status_code == 200
        session_id = new_resp.headers.get(ACP_SESSION_ID_HEADER)
        assert isinstance(session_id, str)
        assert session_id == new_resp.json()["result"]["sessionId"]

        sse_frames: list[dict[str, Any]] = []
        stream_ready = asyncio.Event()

        async def _consume_sse() -> None:
            async with client.stream(
                "GET",
                "/acp",
                headers={
                    "Accept": "text/event-stream",
                    ACP_CONNECTION_ID_HEADER: conn_id,
                },
            ) as response:
                assert response.status_code == 200
                stream_ready.set()
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        payload = decode_json(line[len("data:") :].strip())
                        if isinstance(payload, dict):
                            sse_frames.append(payload)

        sse_task = asyncio.create_task(_consume_sse())
        await asyncio.wait_for(stream_ready.wait(), timeout=2.0)

        prompt_resp = await client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Hello over HTTP"}],
                },
            },
        )
        assert prompt_resp.status_code == 200
        assert prompt_resp.json()["result"]["stopReason"] == "end_turn"

        del_resp = await client.delete("/acp", headers={ACP_CONNECTION_ID_HEADER: conn_id})
        assert del_resp.status_code == 204
        await asyncio.wait_for(sse_task, timeout=2.0)

        chunks = [
            frame["params"]["update"]["content"]["text"]
            for frame in sse_frames
            if frame.get("method") == "session/update"
            and frame["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        assert "".join(chunks) == "Hello HTTP ACP"

        post_after_delete = await client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={"jsonrpc": "2.0", "id": 4, "method": "session/list", "params": {}},
        )
        assert post_after_delete.status_code == 404


def test_acp_http_post_prompt_inline_sse_stream() -> None:
    """POST session/prompt with Accept: text/event-stream streams updates and final JSON-RPC result."""
    plugin = _build_plugin(ACPConfig(path="/acp", enable_http_transport=True))

    with create_test_client(route_handlers=[], plugins=[plugin]) as client:
        init_resp = client.post(
            "/acp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
        )
        conn_id = init_resp.headers[ACP_CONNECTION_ID_HEADER]

        new_resp = client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}},
        )
        session_id = new_resp.headers[ACP_SESSION_ID_HEADER]

        prompt_resp = client.post(
            "/acp",
            headers={
                ACP_CONNECTION_ID_HEADER: conn_id,
                "Accept": "text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Stream inline"}],
                },
            },
        )
        assert prompt_resp.status_code == 200
        assert "text/event-stream" in prompt_resp.headers["content-type"]

        events = _parse_sse_data_events(prompt_resp.text)
        chunks = [
            ev["params"]["update"]["content"]["text"]
            for ev in events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        assert "".join(chunks) == "Hello HTTP ACP"
        assert events[-1]["id"] == 3
        assert events[-1]["result"]["stopReason"] == "end_turn"


@pytest.mark.asyncio
async def test_acp_http_mid_turn_permission_response_correlation() -> None:
    """Server outbound session/request_permission over GET SSE resolves via POST 202 response."""
    responses = [
        [
            ModelDelta(
                event_type="tool_call",
                tool_name="acp_fs_write_text_file",
                call_id="call-1",
                arguments={"path": "notes.txt", "content": "approved"},
            )
        ],
        [ModelDelta(event_type="delta", text="Written.")],
    ]
    plugin = _build_plugin(ACPConfig(path="/acp", enable_http_transport=True), responses=responses)
    app = Litestar(route_handlers=[], plugins=[plugin])

    async with (
        app.lifespan(),
        httpx2.AsyncClient(transport=ASGIStreamingTransport(app), base_url="http://testserver.local") as client,
    ):
        init_resp = await client.post(
            "/acp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"writeTextFile": True}},
                },
            },
        )
        conn_id = init_resp.headers[ACP_CONNECTION_ID_HEADER]

        new_resp = await client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/workspace"}},
        )
        session_id = new_resp.headers[ACP_SESSION_ID_HEADER]

        received_methods: list[str] = []
        stream_ready = asyncio.Event()

        async def _driver() -> None:
            async with client.stream(
                "GET",
                "/acp",
                headers={
                    "Accept": "text/event-stream",
                    ACP_CONNECTION_ID_HEADER: conn_id,
                },
            ) as response:
                assert response.status_code == 200
                stream_ready.set()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    frame = decode_json(line[len("data:") :].strip())
                    if not isinstance(frame, dict):
                        continue
                    method = frame.get("method")
                    if method == "session/request_permission":
                        received_methods.append(method)
                        ack = await client.post(
                            "/acp",
                            headers={ACP_CONNECTION_ID_HEADER: conn_id},
                            json={
                                "jsonrpc": "2.0",
                                "id": frame["id"],
                                "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                            },
                        )
                        assert ack.status_code == 202
                    elif method == "fs/write_text_file":
                        received_methods.append(method)
                        ack = await client.post(
                            "/acp",
                            headers={ACP_CONNECTION_ID_HEADER: conn_id},
                            json={"jsonrpc": "2.0", "id": frame["id"], "result": {}},
                        )
                        assert ack.status_code == 202

        driver_task = asyncio.create_task(_driver())
        await asyncio.wait_for(stream_ready.wait(), timeout=2.0)

        prompt_resp = await client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Write notes.txt"}],
                },
            },
        )
        assert prompt_resp.status_code == 200
        assert prompt_resp.json()["result"]["stopReason"] == "end_turn"

        del_resp = await client.delete("/acp", headers={ACP_CONNECTION_ID_HEADER: conn_id})
        assert del_resp.status_code == 204
        await asyncio.wait_for(driver_task, timeout=2.0)

        assert received_methods == ["session/request_permission", "fs/write_text_file"]


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_acp_http_owner_isolation_rejects_wrong_owner_with_404(method: str) -> None:
    """Another principal using an existing Acp-Connection-Id receives 404 Not Found."""
    plugin = _build_plugin(ACPConfig(path="/acp", enable_http_transport=True))
    auth_mw = _HeaderUserAuthMiddleware()

    with create_test_client(route_handlers=[], plugins=[plugin], middleware=[auth_mw]) as client:
        init_resp = client.post(
            "/acp",
            headers={"X-Test-User": "alice"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        )
        assert init_resp.status_code == 200
        conn_id = init_resp.headers[ACP_CONNECTION_ID_HEADER]

        headers: dict[str, str] = {
            "X-Test-User": "bob",
            ACP_CONNECTION_ID_HEADER: conn_id,
        }
        kwargs: dict[str, Any] = {"headers": headers}
        if method == "POST":
            kwargs["json"] = {"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}
        elif method == "GET":
            headers["Accept"] = "text/event-stream"

        resp = client.request(method, "/acp", **kwargs)
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == ACP_RESOURCE_NOT_FOUND


@pytest.mark.parametrize(
    ("config_kwargs", "method", "headers", "content", "expected_status", "expected_code"),
    [
        pytest.param(
            {"allowed_origins": ("https://trusted.example",)},
            "POST",
            {"Origin": "https://evil.example", "Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}),
            403,
            INVALID_PARAMS,
            id="disallowed-origin-allowlist",
        ),
        pytest.param(
            {},
            "POST",
            {"Origin": "https://evil.example", "Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}),
            403,
            INVALID_PARAMS,
            id="cross-origin-fail-closed-default",
        ),
        pytest.param(
            {"allowed_hosts": ("api.trusted.example",)},
            "POST",
            {"Host": "evil.example", "Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}),
            403,
            INVALID_PARAMS,
            id="disallowed-host",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "text/plain"},
            b"{}",
            415,
            INVALID_REQUEST,
            id="unsupported-content-type",
        ),
        pytest.param(
            {"max_message_bytes": 64},
            "POST",
            {"Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"pad": "x" * 128}}),
            413,
            INVALID_REQUEST,
            id="oversized-post-body",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "application/json"},
            b"not-valid-json",
            400,
            PARSE_ERROR,
            id="invalid-json",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "application/json"},
            encode_json([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}]),
            400,
            INVALID_REQUEST,
            id="batch-json-array",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": None, "method": "initialize", "params": {"protocolVersion": 1}}),
            400,
            INVALID_REQUEST,
            id="null-id-request",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "application/json"},
            encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}),
            400,
            INVALID_REQUEST,
            id="post-missing-connection-id",
        ),
        pytest.param(
            {},
            "POST",
            {"Content-Type": "application/json", ACP_CONNECTION_ID_HEADER: "unknown-conn"},
            encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}),
            404,
            ACP_RESOURCE_NOT_FOUND,
            id="post-unknown-connection-id",
        ),
        pytest.param(
            {},
            "GET",
            {"Accept": "application/json", ACP_CONNECTION_ID_HEADER: "any-conn"},
            b"",
            406,
            INVALID_REQUEST,
            id="get-missing-event-stream-accept",
        ),
        pytest.param(
            {},
            "GET",
            {"Accept": "text/event-stream"},
            b"",
            400,
            INVALID_REQUEST,
            id="get-missing-connection-id",
        ),
        pytest.param(
            {},
            "GET",
            {"Accept": "text/event-stream", ACP_CONNECTION_ID_HEADER: "unknown-conn"},
            b"",
            404,
            ACP_RESOURCE_NOT_FOUND,
            id="get-unknown-connection-id",
        ),
        pytest.param(
            {},
            "DELETE",
            {},
            b"",
            400,
            INVALID_REQUEST,
            id="delete-missing-connection-id",
        ),
        pytest.param(
            {},
            "DELETE",
            {ACP_CONNECTION_ID_HEADER: "unknown-conn"},
            b"",
            404,
            ACP_RESOURCE_NOT_FOUND,
            id="delete-unknown-connection-id",
        ),
    ],
)
def test_acp_http_security_and_framing_matrix(
    config_kwargs: dict[str, Any],
    method: str,
    headers: dict[str, str],
    content: bytes,
    expected_status: int,
    expected_code: int,
) -> None:
    """ACP HTTP routes enforce Host, Origin, Content-Type, size, JSON-RPC framing, and header contracts."""
    config = ACPConfig(path="/acp", enable_http_transport=True, **config_kwargs)
    plugin = _build_plugin(config)

    with create_test_client(route_handlers=[], plugins=[plugin]) as client:
        resp = client.request(method, "/acp", headers=headers, content=content)
        assert resp.status_code == expected_status
        assert resp.json()["error"]["code"] == expected_code


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_acp_http_guards_apply_to_all_methods(method: str) -> None:
    """ACPConfig.guards applies identically to POST, GET, and DELETE HTTP handlers."""
    config = ACPConfig(path="/acp", enable_http_transport=True, guards=(_rejecting_guard,))
    plugin = _build_plugin(config)

    with create_test_client(route_handlers=[], plugins=[plugin]) as client:
        resp = client.request(
            method,
            "/acp",
            headers={"Accept": "text/event-stream", "Content-Type": "application/json"},
            content=encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}),
        )
        assert resp.status_code == 403


def test_acp_http_plugin_lifecycle_cleanup_and_opt_merging() -> None:
    """LitestarACP merges route_opt/auth on HTTP routes and closes connections on shutdown."""
    config = ACPConfig(
        path="/acp",
        enable_http_transport=True,
        route_opt={"extra_opt": True},
        auth="test-token-placeholder",
    )
    plugin = _build_plugin(config)
    app = Litestar(route_handlers=[], plugins=[plugin])

    assert plugin.http_connection_manager is not None

    http_handlers = [
        handler
        for route in app.routes
        if route.path == "/acp"
        for handler in getattr(route, "route_handlers", ())
        if getattr(handler, "http_methods", set()) != {"OPTIONS"}
    ]
    assert len(http_handlers) == 3
    for handler in http_handlers:
        assert handler.opt["extra_opt"] is True
        assert handler.opt["auth"] == "test-token-placeholder"

    async def _run() -> None:
        async with AsyncTestClient(app=app) as client:
            init_resp = await client.post(
                "/acp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
            )
            assert init_resp.status_code == 200
            assert plugin.http_connection_manager is not None
            assert plugin.http_connection_manager.active_connection_count == 1
        assert plugin.http_connection_manager is not None
        assert plugin.http_connection_manager.active_connection_count == 0

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_acp_http_concurrent_posts_isolate_per_request_context() -> None:
    """Concurrent HTTP POSTs on one Acp-Connection-Id preserve per-request context without mutating state.context."""
    both_entered = asyncio.Event()
    entered_count = 0
    observed: dict[str, str] = {}

    @tool(description="Capture request trace header.", read_only=True)
    async def capture_trace(label: str, context: ToolContext) -> str:
        """Read X-Request-Trace from the current HTTP request after overlapping with a sibling call."""
        nonlocal entered_count
        req = context.request
        header_before = req.headers.get("x-request-trace", "") if req is not None else ""
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        req_after = context.request
        header_after = req_after.headers.get("x-request-trace", "") if req_after is not None else ""
        observed[label] = f"{header_before}:{header_after}"
        return observed[label]

    class _LabelRoutingModel:
        async def stream_turn(self, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            messages = kwargs["messages"]
            if any(m.role == "tool" for m in messages):
                yield ModelDelta(event_type="delta", text="done")
                return
            label = str(messages[-1].content)
            yield ModelDelta(
                event_type="tool_call", tool_name="capture_trace", call_id=f"c-{label}", arguments={"label": label}
            )

    plugin = LitestarACP(
        Agent(name="assistant", tools=[capture_trace], model=_LabelRoutingModel()),
        config=ACPConfig(path="/acp", enable_http_transport=True),
    )
    app = Litestar(route_handlers=[], plugins=[plugin])

    async with (
        app.lifespan(),
        httpx2.AsyncClient(transport=ASGIStreamingTransport(app), base_url="http://testserver.local") as client,
    ):
        init_resp = await client.post(
            "/acp",
            headers={"X-Request-Trace": "init-trace"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        )
        assert init_resp.status_code == 200
        conn_id = init_resp.headers[ACP_CONNECTION_ID_HEADER]
        assert plugin.http_connection_manager is not None
        conn = await plugin.http_connection_manager.get_connection(conn_id, owner_id="anonymous")
        assert conn is not None
        assert conn.state.context is None

        s1 = (
            await client.post(
                "/acp",
                headers={ACP_CONNECTION_ID_HEADER: conn_id},
                json={"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}},
            )
        ).json()["result"]["sessionId"]
        s2 = (
            await client.post(
                "/acp",
                headers={ACP_CONNECTION_ID_HEADER: conn_id},
                json={"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {}},
            )
        ).json()["result"]["sessionId"]

        resp_a, resp_b = await asyncio.gather(
            client.post(
                "/acp",
                headers={ACP_CONNECTION_ID_HEADER: conn_id, "X-Request-Trace": "trace-a"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/prompt",
                    "params": {"sessionId": s1, "prompt": [{"type": "text", "text": "a"}]},
                },
            ),
            client.post(
                "/acp",
                headers={ACP_CONNECTION_ID_HEADER: conn_id, "X-Request-Trace": "trace-b"},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "session/prompt",
                    "params": {"sessionId": s2, "prompt": [{"type": "text", "text": "b"}]},
                },
            ),
        )
        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert resp_a.json()["result"]["stopReason"] == "end_turn"
        assert resp_b.json()["result"]["stopReason"] == "end_turn"
        assert observed == {"a": "trace-a:trace-a", "b": "trace-b:trace-b"}
        assert conn.state.context is None


@pytest.mark.parametrize("accept_sse", [False, True])
def test_acp_http_prompt_maps_unexpected_provider_error_to_jsonrpc_internal_error(accept_sse: bool) -> None:
    """Unexpected model errors in HTTP session/prompt return JSON-RPC -32603 over both JSON and SSE."""

    class _FailingStream:
        def __aiter__(self) -> "_FailingStream":
            return self

        async def __anext__(self) -> ModelDelta:
            msg = "provider crashed"
            raise RuntimeError(msg)

    class _FailingModel:
        def stream_turn(self, **_kwargs: Any) -> AsyncIterator[ModelDelta]:
            return _FailingStream()

    plugin = LitestarACP(
        Agent(name="broken", instructions="Fail cleanly."),
        config=ACPConfig(path="/acp", enable_http_transport=True),
        default_model=_FailingModel(),
    )
    with create_test_client(route_handlers=[], plugins=[plugin]) as client:
        init_resp = client.post(
            "/acp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        )
        conn_id = init_resp.headers[ACP_CONNECTION_ID_HEADER]
        new_resp = client.post(
            "/acp",
            headers={ACP_CONNECTION_ID_HEADER: conn_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/work"}},
        )
        sid = new_resp.json()["result"]["sessionId"]
        headers = {ACP_CONNECTION_ID_HEADER: conn_id}
        if accept_sse:
            headers["Accept"] = "text/event-stream"
        prompt_resp = client.post(
            "/acp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "boom"}]},
            },
        )
        assert prompt_resp.status_code == 200
        if accept_sse:
            events = [
                decode_json(line[len("data: ") :])
                for line in prompt_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            assert events[-1]["id"] == 3
            assert events[-1]["error"]["code"] == INTERNAL_ERROR
        else:
            body = prompt_resp.json()
            assert body["id"] == 3
            assert body["error"]["code"] == INTERNAL_ERROR

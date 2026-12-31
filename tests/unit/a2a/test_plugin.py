import asyncio
import json
import time
from collections.abc import AsyncGenerator
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import anyio
import anyio.lowlevel
import pytest

from tests.conftest import NO_LOGGING_KWARGS

pytest.importorskip("a2a")

from a2a.client.card_resolver import parse_agent_card
from a2a.client.errors import A2AClientError
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport
from a2a.compat.v0_3.rest_transport import CompatRestTransport
from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler, RequestHandler
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentSkill,
    Artifact,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from anyio.lowlevel import checkpoint
from google.protobuf.json_format import MessageToDict  # type: ignore[import-untyped]
from litestar import Litestar, Request, get, post
from litestar.config.csrf import CSRFConfig
from litestar.connection import ASGIConnection
from litestar.datastructures import Headers
from litestar.enums import ScopeType
from litestar.exceptions import ImproperlyConfiguredException, NotAuthorizedException, PermissionDeniedException
from litestar.handlers import BaseRouteHandler
from litestar.middleware import ASGIMiddleware
from litestar.plugins import InitPlugin
from litestar.response import ServerSentEvent
from litestar.testing import AsyncTestClient

from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.a2a import A2AConfig, LitestarA2A
from litestar_mcp.a2a.file_uri_policy import FileUriPolicy, FileUriPolicyError, validate_file_uri
from litestar_mcp.a2a.plugin import BoundedInMemoryTaskStore, _JsonRpcTransport, _LitestarUser
from litestar_mcp.core import _typing

if TYPE_CHECKING:
    from litestar.config.app import AppConfig
    from litestar.types import ASGIApp, Receive, Scope, Send


def make_card(path: str = "/a2a") -> AgentCard:
    return AgentCard(
        name="Test agent",
        description="Test agent",
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id="test", name="Test", description="Test request handling", tags=["test"])],
        capabilities=AgentCapabilities(streaming=True, extended_agent_card=True),
        supported_interfaces=[
            AgentInterface(
                url=f"https://example.com{path}",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
    )


@pytest.mark.anyio
async def test_serves_official_agent_card_and_closes_handler() -> None:
    handler = AsyncMock()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.get("/.well-known/agent-card.json")

    assert response.status_code == 200
    assert parse_agent_card(response.json()) == make_card()
    handler.aclose.assert_awaited_once()


def test_rejects_card_whose_interface_does_not_match_mount() -> None:
    with pytest.raises(ValueError, match="matching the A2A path"):
        LitestarA2A(make_card("/wrong"), AsyncMock())


def test_rejects_application_owned_route_collision() -> None:
    @get("/a2a")
    async def owned() -> None: ...

    with pytest.raises(ValueError, match="A2A route collision"):
        Litestar(route_handlers=[owned], plugins=[LitestarA2A(make_card(), AsyncMock())])


class _RouteOwner(InitPlugin):
    """Companion plugin that registers an application-owned ``/a2a`` handler."""

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        @get("/a2a")
        async def owned() -> None: ...

        app_config.route_handlers.append(owned)
        return app_config


@pytest.mark.parametrize("registration", ["route_handlers", "earlier_plugin"])
def test_collision_detection_is_order_independent(registration: str) -> None:
    a2a = LitestarA2A(make_card(), AsyncMock())

    @get("/a2a")
    async def owned() -> None: ...

    with pytest.raises(ValueError, match="A2A route collision"):
        if registration == "route_handlers":
            Litestar(plugins=[a2a], route_handlers=[owned])
        else:
            Litestar(plugins=[_RouteOwner(), a2a])


def test_mcp_router_mount_collision_is_reported_by_the_adapter() -> None:
    mcp = LitestarMCP(MCPConfig(base_path="/a2a"))

    with pytest.raises(ValueError, match="A2A route collision: /a2a"):
        Litestar(plugins=[mcp, LitestarA2A(make_card(), AsyncMock())])


def test_mcp_router_mounted_after_a2a_is_rejected_by_litestar() -> None:
    mcp = LitestarMCP(MCPConfig(base_path="/a2a"))

    with pytest.raises(ImproperlyConfiguredException, match="Handler already registered"):
        Litestar(plugins=[LitestarA2A(make_card(), AsyncMock()), mcp])


def test_config_requires_absolute_paths() -> None:
    with pytest.raises(ValueError, match="must start"):
        A2AConfig(path="a2a")


@pytest.mark.anyio
async def test_dispatches_jsonrpc_to_official_request_handler() -> None:
    handler = AsyncMock()
    handler.on_message_send.return_value = Message(
        message_id="reply-1",
        role=Role.ROLE_AGENT,
        parts=[Part(text="hello")],
    )
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "request-1",
                        "role": "ROLE_USER",
                        "parts": [{"text": "hello"}],
                    }
                },
            },
        )

    assert response.status_code == 200
    assert response.json()["result"]["message"]["messageId"] == "reply-1"
    handler.on_message_send.assert_awaited_once()


@pytest.mark.anyio
async def test_official_jsonrpc_client_dispatches_through_litestar() -> None:
    handler = AsyncMock()
    handler.on_message_send.return_value = Message(
        message_id="official-reply",
        role=Role.ROLE_AGENT,
        parts=[Part(text="hello")],
    )
    card = make_card()
    app = Litestar(plugins=[LitestarA2A(card, handler)])

    async with AsyncTestClient(app=app) as http_client:
        http_client.headers["A2A-Version"] = "1.0"
        transport = JsonRpcTransport(http_client, card, "http://testserver.local/a2a")
        response = await transport.send_message(
            SendMessageRequest(
                message=Message(
                    message_id="official-request",
                    role=Role.ROLE_USER,
                    parts=[Part(text="hello")],
                )
            )
        )

    assert response.message.message_id == "official-reply"


@pytest.mark.anyio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_uses_litestar_context_builder(asynchronous: bool) -> None:
    observed_request: Request[Any, Any, Any] | None = None
    context = ServerCallContext(tenant="authorized")

    def build_context(request: Request[Any, Any, Any], prepared: ServerCallContext) -> ServerCallContext:
        nonlocal observed_request
        observed_request = request
        assert prepared.tenant == "requested"
        assert prepared.state["method"] == "GetTask"
        assert prepared.state["request_id"] == "x"
        context.state["headers"] = dict(request.headers)
        return context

    async def build_context_async(request: Request[Any, Any, Any], prepared: ServerCallContext) -> ServerCallContext:
        return build_context(request, prepared)

    handler = AsyncMock()
    handler.on_get_task.return_value = None
    builder = build_context_async if asynchronous else build_context
    app = Litestar(plugins=[LitestarA2A(make_card(), handler, A2AConfig(context_builder=builder))])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0"},
            json={"jsonrpc": "2.0", "id": "x", "method": "GetTask", "params": {"id": "missing", "tenant": "requested"}},
        )

    assert response.status_code == 200
    assert observed_request is not None
    assert handler.on_get_task.await_args.args[1] is context
    assert context.tenant == "authorized"


@pytest.mark.anyio
async def test_returns_jsonrpc_parse_error_for_malformed_json() -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), AsyncMock())])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a", content=b"{", headers={"content-type": "application/json", "A2A-Version": "1.0"}
        )

    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32700


class StubHandler(RequestHandler):
    def __init__(self) -> None:
        self.contexts: list[ServerCallContext] = []

    async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return None

    async def on_cancel_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return None

    async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
        if context is not None:
            self.contexts.append(context)
        return Message(message_id="reply", role=Role.ROLE_AGENT, parts=[Part(text="ok")])

    async def on_message_send_stream(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
        yield TaskStatusUpdateEvent(
            task_id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
        )

    async def on_create_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_get_task_push_notification_config(self, params: Any, context: ServerCallContext | None = None) -> Any:
        raise NotImplementedError

    async def on_list_task_push_notification_configs(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_delete_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_subscribe_to_task(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

    async def on_get_extended_agent_card(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return make_card()

    async def on_list_tasks(self, params: Any, context: ServerCallContext | None = None) -> Any:
        raise NotImplementedError


def send_payload(method: str = "SendMessage") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {"message": {"messageId": "request-1", "role": "ROLE_USER", "parts": [{"text": "hello"}]}},
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changes",
    [
        {"id": True},
        {"id": False},
        {"id": {}},
        {"id": []},
        {"jsonrpc": "1.0"},
        {"jsonrpc": 2},
        {"method": ""},
        {"method": 1},
        {"params": None},
        {"params": "bad"},
    ],
)
async def test_invalid_envelopes_never_invoke_handler(changes: dict[str, Any]) -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json={**send_payload(), **changes})

    assert response.json()["error"]["code"] == -32600
    assert handler.contexts == []


@pytest.mark.anyio
async def test_by_position_params_are_invalid_params() -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json={**send_payload(), "params": []})

    assert response.json()["error"]["code"] == -32602
    assert handler.contexts == []


@pytest.mark.anyio
async def test_empty_body_is_a_parse_error() -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, content=b"")

    assert response.json()["error"]["code"] == -32700
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("request_id", ["rpc-1", 0, -2, 1.25, None])
@pytest.mark.parametrize("failure", [False, True])
async def test_request_ids_are_preserved_in_success_and_error(request_id: Any, failure: bool) -> None:
    handler = AsyncMock()
    handler.on_message_send.return_value = Message(message_id="reply", role=Role.ROLE_AGENT)
    if failure:
        handler.on_message_send.side_effect = TaskNotFoundError()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json={**send_payload(), "id": request_id})

    assert response.json()["id"] == request_id
    assert ("error" if failure else "result") in response.json()
    handler.on_message_send.assert_awaited_once()


@pytest.mark.anyio
async def test_notifications_return_no_content_without_execution() -> None:
    handler = StubHandler()
    payload = send_payload()
    del payload["id"]
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=payload)

    assert response.status_code == 204
    assert response.content == b""
    assert handler.contexts == []


@pytest.mark.anyio
async def test_omitted_params_default_to_empty_object() -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a", headers={"A2A-Version": "1.0"}, json={"jsonrpc": "2.0", "id": 1, "method": "GetExtendedAgentCard"}
        )

    assert response.json()["result"] == MessageToDict(make_card())


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_activated_extensions_are_reported_after_handler_activation(streaming: bool) -> None:
    extensions = {"https://ext.example/a", "https://ext.example/b"}
    card = make_card()
    card.capabilities.extensions.extend(AgentExtension(uri=uri, required=True) for uri in extensions)

    class ActivatingHandler(StubHandler):
        async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
            assert context is not None
            context.state["a2a_activated_extensions"] = extensions
            return await super().on_message_send(params, context)

        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            yield await self.on_message_send(params, context)

    app = Litestar(plugins=[LitestarA2A(card, ActivatingHandler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={
                "A2A-Version": "1.0",
                "A2A-Extensions": "https://ext.example/b,https://ext.example/a,https://unknown",
            },
            json=send_payload("SendStreamingMessage" if streaming else "SendMessage"),
        )

    assert response.headers["A2A-Extensions"] == "https://ext.example/a, https://ext.example/b"


@pytest.mark.anyio
async def test_missing_required_extension_never_invokes_handler() -> None:
    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri="https://ext.example/required", required=True))
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(card, handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert response.json()["error"]["code"] == -32008
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "activation",
    [["https://ext.example/a"], "https://ext.example/a", {1}, {"https://unknown"}, {"https://ext.example/b"}],
)
async def test_invalid_extension_activation_returns_generic_error(activation: Any) -> None:
    def activate(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        context.state["a2a_activated_extensions"] = activation
        return context

    card = make_card()
    card.capabilities.extensions.extend(
        AgentExtension(uri=uri) for uri in ("https://ext.example/a", "https://ext.example/b")
    )
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(card, handler, A2AConfig(context_builder=activate))])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a", headers={"A2A-Version": "1.0", "A2A-Extensions": "https://ext.example/a"}, json=send_payload()
        )

    assert response.json()["error"]["code"] == -32603
    assert response.json()["error"]["message"] == "Internal error"
    assert "A2A-Extensions" not in response.headers
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("uri", ["https://ext.example/a\r\nInjected: true", "https://ext.example/a b"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_header_unsafe_extension_activation_is_rejected(uri: str, streaming: bool) -> None:
    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri=uri))

    def activate(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        if not streaming:
            context.state["a2a_activated_extensions"] = {uri}
        return context

    class ActivatingHandler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            assert context is not None
            context.state["a2a_activated_extensions"] = {uri}
            yield await self.on_message_send(params, context)

    app = Litestar(plugins=[LitestarA2A(card, ActivatingHandler(), A2AConfig(context_builder=activate))])
    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0", "A2A-Extensions": uri},
            json=send_payload("SendStreamingMessage" if streaming else "SendMessage"),
        )

    assert response.json()["error"]["code"] == -32603
    assert "A2A-Extensions" not in response.headers
    assert "Injected" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_protocol_error_preserves_valid_extension_activation(streaming: bool) -> None:
    uri = "https://ext.example/a"
    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri=uri))

    class FailingHandler(StubHandler):
        async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
            assert context is not None
            context.state["a2a_activated_extensions"] = {uri}
            raise TaskNotFoundError

        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            yield await self.on_message_send(params, context)

    app = Litestar(plugins=[LitestarA2A(card, FailingHandler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0", "A2A-Extensions": uri},
            json=send_payload("SendStreamingMessage" if streaming else "SendMessage"),
        )

    assert response.json()["error"]["code"] == -32001
    assert response.headers["A2A-Extensions"] == uri


@pytest.mark.anyio
async def test_non_ascii_version_is_rejected() -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={b"A2A-Version": b"\xb9.0"}, json=send_payload())

    assert response.json()["error"]["code"] == -32009
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("version", ["1.0", "1.0.0", "1.0.123", " 1.0\t"])
async def test_supported_version_semantics(version: str) -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": version}, json=send_payload())

    assert "result" in response.json()
    assert len(handler.contexts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "version",
    [None, "", " \t", "0.3", "1", "1.1", "1.999", "2.0", "1.0.0.0", "1.0-rc1", "1. 0", "01.0", "1.00"],
)
async def test_unsupported_versions_never_invoke_context_or_handler(version: str | None) -> None:
    context_builder = Mock(return_value=ServerCallContext())
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler, A2AConfig(context_builder=context_builder))])
    headers = {"A2A-Version": version} if version is not None else {}

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers=headers, json=send_payload())

    assert response.json()["error"]["code"] == -32009
    context_builder.assert_not_called()
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [NotAuthorizedException, PermissionDeniedException])
async def test_context_http_exception_is_handled_by_litestar(error_type: type[Exception]) -> None:
    async def deny(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        raise error_type()

    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler, A2AConfig(context_builder=deny))])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert response.status_code == (401 if error_type is NotAuthorizedException else 403)
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [RuntimeError("private stream detail"), TaskNotFoundError()])
@pytest.mark.parametrize("after_first", [False, True])
async def test_stream_errors_preserve_domain_codes_and_hide_unexpected_details(
    failure: Exception, after_first: bool, caplog: pytest.LogCaptureFixture
) -> None:
    class FailingHandler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            if after_first:
                yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
            raise failure

    app = Litestar(plugins=[LitestarA2A(make_card(), FailingHandler())], **NO_LOGGING_KWARGS)

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload("SendStreamingMessage"))

    code = -32001 if isinstance(failure, TaskNotFoundError) else -32603
    assert f'"code":{code}' in response.text
    assert "private stream detail" not in response.text
    if isinstance(failure, RuntimeError):
        assert "private stream detail" in caplog.text


@pytest.mark.anyio
async def test_streaming_is_served_as_event_stream_to_official_client() -> None:
    card = make_card()
    app = Litestar(plugins=[LitestarA2A(card, StubHandler())])

    async with AsyncTestClient(app=app) as http_client:
        raw = await http_client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload("SendStreamingMessage"))
        http_client.headers["A2A-Version"] = "1.0"
        transport = JsonRpcTransport(http_client, card, "http://testserver.local/a2a")
        payloads = [
            event.WhichOneof("payload")
            async for event in transport.send_message_streaming(
                SendMessageRequest(message=Message(message_id="q", role=Role.ROLE_USER, parts=[Part(text="hi")]))
            )
        ]

    assert raw.headers["content-type"].startswith("text/event-stream")
    assert payloads == ["task", "status_update"]


class _AnonymousPrincipal:
    id = None
    is_authenticated = False


class _StaticPrincipalMiddleware(ASGIMiddleware):
    scopes = (ScopeType.HTTP,)
    exclude_opt_key = "exclude_from_auth"

    def __init__(self, user: Any, auth: Any = None) -> None:
        self._user = user
        self._auth = auth

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        scope["user"] = dict(self._user) if isinstance(self._user, dict) else self._user
        scope["auth"] = self._auth
        await next_app(scope, receive, send)


@pytest.mark.anyio
async def test_anonymous_principal_on_scope_is_not_authenticated() -> None:
    handler = StubHandler()
    app = Litestar(
        middleware=[_StaticPrincipalMiddleware(_AnonymousPrincipal())],
        plugins=[LitestarA2A(make_card(), handler)],
    )

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert "result" in response.json()
    assert handler.contexts[0].user.is_authenticated is False


@pytest.mark.anyio
async def test_anonymous_mapping_principal_on_scope_is_not_authenticated() -> None:
    handler = StubHandler()
    app = Litestar(
        middleware=[_StaticPrincipalMiddleware({"id": None, "is_authenticated": False})],
        plugins=[LitestarA2A(make_card(), handler)],
    )

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert "result" in response.json()
    assert handler.contexts[0].user.is_authenticated is False


@pytest.mark.anyio
async def test_version_check_reads_the_request_header_with_a_bare_context_builder() -> None:
    config = A2AConfig(context_builder=lambda _request, _context: ServerCallContext())
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), config)])

    async with AsyncTestClient(app=app) as client:
        accepted = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())
        rejected = await client.post("/a2a", json=send_payload())

    assert "result" in accepted.json()
    assert rejected.json()["error"]["code"] == -32009


@pytest.mark.anyio
async def test_version_check_rejects_malformed_compatible_major_version() -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.bad"}, json=send_payload())

    assert response.json()["error"]["code"] == -32009


@pytest.mark.anyio
@pytest.mark.parametrize("explicit_exemption", [False, True])
@pytest.mark.parametrize("binding", ["jsonrpc", "http_json"])
async def test_a2a_routes_follow_app_csrf_policy(explicit_exemption: bool, binding: str) -> None:
    @post("/protected")
    async def protected() -> None: ...

    csrf_config = CSRFConfig(secret="s" * 32)
    if explicit_exemption:
        csrf_config.exclude_from_csrf_key = "transport_csrf_exempt"
    route_opt = {csrf_config.exclude_from_csrf_key: True} if explicit_exemption else {}
    handler = StubHandler()
    app = Litestar(
        route_handlers=[protected],
        csrf_config=csrf_config,
        plugins=[LitestarA2A(make_card(), handler, A2AConfig(route_opt=route_opt))],
    )
    rpc_payload = send_payload()
    path, payload = ("/a2a", rpc_payload) if binding == "jsonrpc" else ("/a2a/message:send", rpc_payload["params"])
    assert bool(app.route_handler_method_map[path]["POST"].opt.get(csrf_config.exclude_from_csrf_key)) is (
        explicit_exemption
    )

    async with AsyncTestClient(app=app) as client:
        card = await client.get("/.well-known/agent-card.json")
        assert card.status_code == 200
        assert parse_agent_card(card.json()) == make_card()
        assert (await client.post("/protected")).status_code == 403
        version_header = {"A2A-Version": "1.0"}
        if not explicit_exemption:
            missing = await client.post(path, headers=version_header, json=payload)
            mismatched = await client.post(
                path, headers={**version_header, csrf_config.header_name: "invalid"}, json=payload
            )
            assert missing.status_code == mismatched.status_code == 403
            assert handler.contexts == []

        allowed_headers = dict(version_header)
        if not explicit_exemption:
            allowed_headers[csrf_config.header_name] = client.cookies[csrf_config.cookie_name]
        response = await client.post(path, headers=allowed_headers, json=payload)
        assert response.status_code == 200
        assert "reply" in response.text

    assert len(handler.contexts) == 1


@pytest.mark.anyio
async def test_guards_apply_to_rpc_route() -> None:
    def deny(connection: ASGIConnection[Any, Any, Any, Any], handler: BaseRouteHandler) -> None:
        raise PermissionDeniedException

    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), A2AConfig(guards=[deny]))])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert response.status_code == 403


def test_route_opt_is_merged_onto_rpc_route() -> None:
    config = A2AConfig(route_opt={"custom": "value"})
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), config)])

    handler = app.route_handler_method_map["/a2a"]["POST"]

    assert handler.opt["custom"] == "value"
    assert "exclude_from_csrf" not in handler.opt


@pytest.mark.anyio
async def test_a2a_routes_are_hidden_from_openapi_unless_enabled() -> None:
    hidden = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])
    shown = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), A2AConfig(include_in_schema=True))])

    async with AsyncTestClient(app=hidden) as client:
        hidden_paths = (await client.get("/schema/openapi.json")).json()["paths"]
    async with AsyncTestClient(app=shown) as client:
        shown_paths = (await client.get("/schema/openapi.json")).json()["paths"]

    assert "/a2a" not in hidden_paths
    assert "/a2a" in shown_paths


@pytest.mark.anyio
async def test_agent_card_sends_cache_headers_and_honours_if_none_match() -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    async with AsyncTestClient(app=app) as client:
        first = await client.get("/.well-known/agent-card.json")
        second = await client.get("/.well-known/agent-card.json", headers={"If-None-Match": first.headers["etag"]})

    assert first.headers["cache-control"].startswith("public, max-age=")
    assert second.status_code == 304


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("-inf"), float("nan")])
def test_cleanup_timeout_must_be_positive_and_finite(timeout: float) -> None:
    with pytest.raises(ValueError, match="stream_cleanup_timeout must be positive and finite"):
        A2AConfig(stream_cleanup_timeout=timeout)


@pytest.mark.anyio
@pytest.mark.parametrize("after_first", [False, True])
async def test_invalid_stream_payload_is_validated_before_sending(after_first: bool) -> None:
    class Handler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            if after_first:
                yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
            yield object()

    app = Litestar(plugins=[LitestarA2A(make_card(), Handler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload("SendStreamingMessage"))

    assert '"code":-32603' in response.text
    assert response.headers["content-type"].startswith("text/event-stream" if after_first else "application/json")


@pytest.mark.anyio
async def test_http_exception_during_stream_prefetch_uses_native_response() -> None:
    class Handler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            if context is not None:
                raise PermissionDeniedException
            yield Message(message_id="fallback", role=Role.ROLE_AGENT, parts=[Part(text="fallback")])

    app = Litestar(plugins=[LitestarA2A(make_card(), Handler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload("SendStreamingMessage"))

    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/json")


@pytest.mark.anyio
async def test_empty_stream_finishes_without_an_event() -> None:
    class Handler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            return
            yield

    app = Litestar(plugins=[LitestarA2A(make_card(), Handler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload("SendStreamingMessage"))

    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == b""


@pytest.mark.anyio
async def test_extension_headers_freeze_before_producer_read_ahead() -> None:
    uri = "https://ext.example/late"
    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri=uri))

    class Handler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            assert context is not None
            yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
            context.state["a2a_activated_extensions"] = {uri}
            yield TaskStatusUpdateEvent(
                task_id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
            )

    app = Litestar(plugins=[LitestarA2A(card, Handler())])
    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a", headers={"A2A-Version": "1.0", "A2A-Extensions": uri}, json=send_payload("SendStreamingMessage")
        )

    assert response.headers["content-type"].startswith("text/event-stream")
    assert "A2A-Extensions" not in response.headers
    assert '"state":"TASK_STATE_COMPLETED"' in response.text


@pytest.mark.anyio
async def test_stream_owner_concurrent_close_preserves_awaited_cleanup() -> None:
    from litestar_mcp.core._streaming import StreamOwner

    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    finalized = asyncio.Event()
    owner: StreamOwner[int, None] = StreamOwner(1, 1)

    async def produce(sender: Any) -> None:
        try:
            await sender.send(1)
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            await anyio.lowlevel.checkpoint()
            finalized.set()

    owner.start(produce)
    assert await owner.receiver.receive() == 1
    first = asyncio.create_task(owner.close())
    await cleanup_started.wait()
    second = asyncio.create_task(owner.close())
    await anyio.lowlevel.checkpoint()
    assert not second.done()
    first.cancel()
    await anyio.lowlevel.checkpoint()
    release_cleanup.set()
    with anyio.fail_after(1):
        results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert results[1] is None
    assert finalized.is_set()
    await owner.close()


@pytest.mark.anyio
async def test_stream_owner_close_before_producer_runs_closes_channel() -> None:
    from litestar_mcp.core._streaming import StreamOwner

    called = False
    owner: StreamOwner[int, None] = StreamOwner(1, 1)

    async def produce(sender: Any) -> None:
        nonlocal called
        called = True
        await sender.send(1)

    owner.start(produce)
    await owner.close()
    assert not called
    with pytest.raises(anyio.ClosedResourceError):
        await owner.sender.send(1)
    with pytest.raises(anyio.ClosedResourceError):
        await owner.receiver.receive()


@pytest.mark.anyio
async def test_prefetch_receive_failure_aborts_and_awaits_producer_cleanup(caplog: pytest.LogCaptureFixture) -> None:
    entered = asyncio.Event()
    finalized = asyncio.Event()

    class Handler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            try:
                entered.set()
                await asyncio.Event().wait()
                yield Message(message_id="reply", role=Role.ROLE_AGENT, parts=[Part(text="reply")])
            finally:
                await checkpoint()
                await checkpoint()
                finalized.set()

    app = Litestar(plugins=[LitestarA2A(make_card(), Handler())], **NO_LOGGING_KWARGS)
    requested = False
    sent: list[dict[str, Any]] = []
    scope: Any = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/a2a",
        "raw_path": b"/a2a",
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"), (b"a2a-version", b"1.0")],
    }

    async def receive() -> Any:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": json.dumps(send_payload("SendStreamingMessage")).encode()}
        await entered.wait()
        msg = "socket receive failed"
        raise OSError(msg)

    async def send(message: Any) -> None:
        sent.append(message)

    with anyio.fail_after(1):
        await app(scope, receive, send)
    assert not sent
    assert finalized.is_set()
    assert "ASGI receive failed during stream prefetch" in caplog.text


def test_trailing_slash_path_still_collides_with_application_route() -> None:
    @get("/a2a")
    async def owned() -> None: ...

    with pytest.raises(ValueError, match="A2A route collision"):
        Litestar(route_handlers=[owned], plugins=[LitestarA2A(make_card(), AsyncMock(), A2AConfig(path="/a2a/"))])


def test_config_normalises_trailing_slashes() -> None:
    config = A2AConfig(path="/agents/", agent_card_path="/card.json/")

    assert config.path == "/agents"
    assert config.agent_card_path == "/card.json"
    assert A2AConfig(path="/").path == "/"


@pytest.mark.parametrize(
    ("principal", "expected"),
    [
        (None, ""),
        ({"email": "a@example.com"}, ""),
        (object(), ""),
        ({"id": 7}, "7"),
        ({"sub": "user-1"}, "user-1"),
    ],
)
def test_owner_key_is_stable_without_recognised_identity_attributes(principal: Any, expected: str) -> None:
    from litestar_mcp.a2a.plugin import _LitestarUser

    assert _LitestarUser(principal).user_name == expected


@pytest.mark.anyio
async def test_missing_required_extension_never_invokes_context_builder() -> None:
    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri="https://ext.example/required", required=True))
    context_builder = Mock(return_value=ServerCallContext())
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(card, handler, A2AConfig(context_builder=context_builder))])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert response.json()["error"]["code"] == -32008
    context_builder.assert_not_called()
    assert handler.contexts == []


@pytest.mark.anyio
async def test_authenticated_principal_without_owner_key_fails_closed() -> None:
    handler = StubHandler()
    app = Litestar(
        middleware=[_StaticPrincipalMiddleware({"email": "a@example.com", "is_authenticated": True})],
        plugins=[LitestarA2A(make_card(), handler)],
    )

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert response.json()["error"] == {"code": -32603, "message": "Internal error"}
    assert handler.contexts == []


@pytest.mark.anyio
async def test_context_builder_can_supply_the_owner_for_such_a_principal() -> None:
    from a2a.auth.user import User

    class EmailUser(User):
        @property
        def is_authenticated(self) -> bool:
            return True

        @property
        def user_name(self) -> str:
            return "a@example.com"

    def set_user(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        context.user = EmailUser()
        return context

    handler = StubHandler()
    app = Litestar(
        middleware=[_StaticPrincipalMiddleware({"email": "a@example.com", "is_authenticated": True})],
        plugins=[LitestarA2A(make_card(), handler, A2AConfig(context_builder=set_user))],
    )

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json=send_payload())

    assert "result" in response.json()
    assert handler.contexts[0].user.user_name == "a@example.com"


def test_display_name_is_not_an_owner_key() -> None:
    from litestar_mcp.a2a.plugin import _LitestarUser

    assert _LitestarUser({"display_name": "Alice"}).user_name == ""


@pytest.mark.anyio
async def test_default_context_exposes_litestar_request_state() -> None:
    handler = StubHandler()
    app = Litestar(
        middleware=[_StaticPrincipalMiddleware({"id": None, "is_authenticated": False})],
        plugins=[LitestarA2A(make_card(), handler)],
    )

    async with AsyncTestClient(app=app) as client:
        await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0", "A2A-Extensions": "https://ext.example/a", "X-Trace": "t-1"},
            json=send_payload(),
        )

    context = handler.contexts[0]
    assert context.user.is_authenticated is False
    assert context.requested_extensions == {"https://ext.example/a"}
    assert context.state["auth"] is None
    assert context.state["headers"]["x-trace"] == "t-1"
    assert isinstance(context.state["litestar_state"], dict)


@pytest.mark.parametrize(
    "url",
    ["https://example.com/a2a", "https://example.com/agents/a2a", "https://example.com/agents/a2a/"],
)
def test_card_interface_may_include_a_mount_prefix(url: str) -> None:
    card = make_card()
    card.supported_interfaces[0].url = url

    plugin = LitestarA2A(card, AsyncMock())
    app = Litestar(plugins=[plugin])

    assert plugin.config.path == "/a2a"
    assert plugin.agent_card.supported_interfaces[0].url == url
    route_paths = {route_obj.path for route_obj in app.routes}
    assert "/a2a" in route_paths
    assert "/.well-known/agent-card.json" in route_paths


def test_card_interface_path_must_end_with_the_mount() -> None:
    card = make_card()
    card.supported_interfaces[0].url = "https://example.com/xa2a"

    with pytest.raises(ValueError, match="matching the A2A path"):
        LitestarA2A(card, AsyncMock())


def test_card_interface_accepts_a_1_0_patch_version() -> None:
    card = make_card()
    card.supported_interfaces[0].protocol_version = "1.0.2"

    plugin = LitestarA2A(card, AsyncMock())
    assert plugin.agent_card.supported_interfaces[0].protocol_version == "1.0.2"
    assert plugin.config.path == "/a2a"


@pytest.mark.anyio
@pytest.mark.parametrize("include_artifacts", [False, True])
async def test_list_tasks_omits_artifacts_unless_requested(include_artifacts: bool) -> None:
    from a2a.types import Artifact, ListTasksResponse

    task = Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[Artifact(artifact_id="a", parts=[Part(text="secret")])],
    )
    handler = AsyncMock()
    handler.on_list_tasks.return_value = ListTasksResponse(tasks=[task])
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {"includeArtifacts": include_artifacts}},
        )

    listed = response.json()["result"]["tasks"][0]
    assert ("artifacts" in listed) is include_artifacts


@pytest.mark.anyio
async def test_missing_version_header_names_the_header() -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", json=send_payload())

    error = response.json()["error"]
    assert error["code"] == -32009
    assert "A2A-Version header is required" in error["message"]


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [{}, {"A2A-Version": "0.3"}])
async def test_notifications_are_declined_before_the_version_check(headers: dict[str, str]) -> None:
    handler = StubHandler()
    payload = send_payload()
    del payload["id"]
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        response = await client.post("/a2a", headers=headers, json=payload)

    assert response.status_code == 204
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize("header", ["W/{etag}", '"other", {etag}', "*"])
async def test_agent_card_if_none_match_uses_weak_comparison(header: str) -> None:
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    async with AsyncTestClient(app=app) as client:
        etag = (await client.get("/.well-known/agent-card.json")).headers["etag"]
        response = await client.get("/.well-known/agent-card.json", headers={"If-None-Match": header.format(etag=etag)})

    assert response.status_code == 304


@pytest.mark.anyio
async def test_agent_card_uses_custom_path_and_max_age() -> None:
    config = A2AConfig(agent_card_path="/cards/agent.json", agent_card_max_age=60)
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), config)])

    async with AsyncTestClient(app=app) as client:
        response = await client.get("/cards/agent.json")
        default = await client.get("/.well-known/agent-card.json")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    assert default.status_code == 404


def test_agent_card_max_age_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match="agent_card_max_age"):
        A2AConfig(agent_card_max_age=-1)


@pytest.mark.anyio
@pytest.mark.parametrize("close", ["sync", "missing"])
async def test_shutdown_tolerates_sync_or_missing_aclose(close: str) -> None:
    handler = Mock(spec=[] if close == "missing" else ["aclose"])
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app):
        pass

    if close == "sync":
        handler.aclose.assert_called_once_with()


def test_agent_card_route_opt_is_merged_onto_card_route() -> None:
    config = A2AConfig(agent_card_route_opt={"auth": "public_policy", "custom_flag": True})
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), config)])

    handler = app.route_handler_method_map["/.well-known/agent-card.json"]["GET"]

    assert handler.opt["auth"] == "public_policy"
    assert handler.opt["custom_flag"] is True
    assert handler.opt["exclude_from_auth"] is True
    assert "exclude_from_csrf" not in handler.opt


def test_validate_card_accepts_http_json_and_normalizes_underscore_spelling() -> None:
    card = make_card()
    card.supported_interfaces[0].protocol_binding = "HTTP_JSON"

    plugin = LitestarA2A(card, AsyncMock())
    assert plugin.agent_card.supported_interfaces[0].protocol_binding == "HTTP+JSON"


@pytest.mark.anyio
async def test_tenant_resolution_priority_params_then_path_then_header() -> None:
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        matching_payload = send_payload()
        matching_payload["params"]["tenant"] = "path-tenant"
        ok_match = await client.post(
            "/a2a/path-tenant",
            headers={"A2A-Version": "1.0", "X-A2A-Tenant": "header-tenant"},
            json=matching_payload,
        )
        assert ok_match.status_code == 200
        param_payload = send_payload()
        param_payload["params"]["tenant"] = "param-tenant"
        ok_param = await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0", "X-A2A-Tenant": "header-tenant"},
            json=param_payload,
        )
        assert ok_param.status_code == 200
        await client.post(
            "/a2a/path-tenant",
            headers={"A2A-Version": "1.0", "X-A2A-Tenant": "header-tenant"},
            json=send_payload(),
        )
        await client.post(
            "/a2a",
            headers={"A2A-Version": "1.0", "X-A2A-Tenant": "header-tenant"},
            json=send_payload(),
        )

    assert [ctx.tenant for ctx in handler.contexts] == [
        "path-tenant",
        "param-tenant",
        "path-tenant",
        "header-tenant",
    ]


@pytest.mark.anyio
async def test_conflicting_path_and_param_tenant_rejected() -> None:
    """Conflicting URL path tenant and params.tenant are rejected on JSON-RPC and HTTP+JSON."""
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])

    async with AsyncTestClient(app=app) as client:
        rpc_payload = send_payload()
        rpc_payload["params"]["tenant"] = "other-tenant"
        rpc_res = await client.post(
            "/a2a/path-tenant",
            headers={"A2A-Version": "1.0"},
            json=rpc_payload,
        )
        assert rpc_res.status_code == 200
        assert rpc_res.json()["error"]["code"] == -32602

        rest_res = await client.post(
            "/a2a/path-tenant/message:send",
            headers={"A2A-Version": "1.0"},
            json={
                "tenant": "other-tenant",
                "message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "hi"}]},
            },
        )
        assert rest_res.status_code == 400
        assert rest_res.json()["error"]["status"] == "INVALID_ARGUMENT"

    assert handler.contexts == []


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("ftp://example.com/a2a", "/a2a"),
        ("javascript://example.com/a2a", "/a2a"),
        ("https://example.com/nested", "/"),
    ],
)
def test_validate_card_rejects_non_http_scheme_and_non_root_url_for_root_path(url: str, path: str) -> None:
    """_validate_card requires http/https schemes and exact root path when mounted at '/'."""
    card = make_card()
    card.supported_interfaces[0].url = url
    with pytest.raises(ValueError, match="AgentCard must advertise"):
        LitestarA2A(card, AsyncMock(), config=A2AConfig(path=path))


@pytest.mark.parametrize(
    ("principal", "expected_name"),
    [
        (MappingProxyType({"id": "", "sub": "alice"}), "alice"),
        (MappingProxyType({"id": "   ", "username": " bob "}), "bob"),
        (MappingProxyType({"id": "   "}), ""),
        (SimpleNamespace(id="  ", sub="carol"), "carol"),
    ],
)
def test_litestar_user_handles_mapping_and_strips_blank_identifiers(principal: Any, expected_name: str) -> None:
    """_LitestarUser supports Mapping principals and skips blank or whitespace identifiers."""
    user = _LitestarUser(principal)
    assert user.user_name == expected_name


@pytest.mark.anyio
async def test_version_header_truncation_conflicting_headers_and_rest_error_handling() -> None:
    """validate_version rejects conflicting headers, truncates long values, and HTTP+JSON maps bad UTF-8 and crashes."""

    class _ExplodingHandler(StubHandler):
        async def on_message_send(self, params: Any, context: Any = None) -> Any:
            msg = "unexpected failure"
            raise RuntimeError(msg)

    app = Litestar(plugins=[LitestarA2A(make_card(), _ExplodingHandler())])
    async with AsyncTestClient(app=app) as client:
        long_ver = "9." + "0" * 120
        long_res = await client.post("/a2a", headers={"A2A-Version": long_ver}, json=send_payload())
        err_msg = long_res.json()["error"]["message"]
        assert long_ver[:64] in err_msg
        assert long_ver not in err_msg

        conflict_res = await client.post(
            "/a2a",
            headers=[("A2A-Version", "1.0"), ("A2A-Version", "2.0")],
            json=send_payload(),
        )
        assert "not supported" in conflict_res.json()["error"]["message"]

        multi_headers = Headers.from_scope({"headers": [(b"a2a-version", b"1.0"), (b"a2a-version", b"2.0")]})  # type: ignore[arg-type]
        with pytest.raises(Exception, match="Conflicting"):
            _JsonRpcTransport.validate_version(SimpleNamespace(headers=multi_headers))  # type: ignore[arg-type]

        bad_utf8 = await client.post(
            "/a2a/message:send",
            headers={"A2A-Version": "1.0", "content-type": "application/json"},
            content=b"\xff\xfe",
        )
        assert bad_utf8.status_code == 400

        crash_res = await client.post(
            "/a2a/message:send",
            headers={"A2A-Version": "1.0"},
            json={"message": {"messageId": "m-crash", "role": "ROLE_USER", "parts": [{"text": "boom"}]}},
        )
        assert crash_res.status_code == 500
        assert crash_res.json()["error"]["status"] == "INTERNAL"


@pytest.mark.anyio
async def test_http_json_rest_transport_send_and_stream() -> None:
    card = make_card()
    handler = StubHandler()
    app = Litestar(plugins=[LitestarA2A(card, handler)])

    async with AsyncTestClient(app=app) as http_client:
        http_client.headers["A2A-Version"] = "1.0"
        transport = RestTransport(http_client, card, "http://testserver.local/a2a")
        sent = await transport.send_message(
            SendMessageRequest(
                message=Message(message_id="rest-req-1", role=Role.ROLE_USER, parts=[Part(text="hello")])
            )
        )
        events = [
            event.WhichOneof("payload")
            async for event in transport.send_message_streaming(
                SendMessageRequest(
                    message=Message(message_id="rest-req-2", role=Role.ROLE_USER, parts=[Part(text="stream")])
                )
            )
        ]

    assert sent.message.message_id == "reply"
    assert events == ["task", "status_update"]


def test_agent_executor_is_wrapped_in_default_request_handler() -> None:
    """Passing an AgentExecutor builds a DefaultRequestHandler for the plugin's card."""

    class _Echo(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None: ...

        async def cancel(self, context: Any, event_queue: Any) -> None: ...

    plugin = LitestarA2A(make_card(), _Echo())

    assert isinstance(plugin.request_handler, DefaultRequestHandler)


def test_a2a_sse_handlers_declare_server_sent_event_return_type() -> None:
    """Verify A2A SSE-capable handlers resolve as ServerSentEvent for AsyncAPI discovery."""
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])

    rpc_handler = app.route_handler_method_map["/a2a"]["POST"]
    stream_handler = app.route_handler_method_map["/a2a/message:stream"]["POST"]
    task_get_handler = app.route_handler_method_map["/a2a/tasks/{task_segment:str}"]["GET"]
    task_post_handler = app.route_handler_method_map["/a2a/tasks/{task_segment:str}"]["POST"]

    assert rpc_handler.parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True
    assert stream_handler.parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True
    assert task_get_handler.parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True
    assert task_post_handler.parsed_fn_signature.return_type.is_subclass_of(ServerSentEvent) is True


def test_a2a_asyncapi_metadata_omitted_when_asyncapi_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify A2A routes carry no AsyncAPI metadata when litestar-asyncapi is absent."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", False)
    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), A2AConfig(include_in_schema=True))])

    assert _typing.ASYNCAPI_OPT_KEY not in app.route_handler_method_map["/a2a"]["POST"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in app.route_handler_method_map["/a2a/message:stream"]["POST"].opt
    assert _typing.ASYNCAPI_OPT_KEY not in app.route_handler_method_map["/a2a/tasks/{task_segment:str}"]["GET"].opt


@pytest.mark.parametrize("include_in_schema", [False, True])
def test_a2a_asyncapi_metadata_attachment_and_unary_isolation(
    monkeypatch: pytest.MonkeyPatch,
    include_in_schema: bool,
) -> None:
    """Verify A2A attaches AsyncAPI metadata only to SSE routes when include_in_schema=True."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", True)
    monkeypatch.setattr(_typing, "AsyncAPIMetadata", _typing.AsyncAPIMetadataStub)
    monkeypatch.setattr(_typing, "AsyncAPIOperationDefinition", _typing.AsyncAPIOperationDefinitionStub)
    monkeypatch.setattr(_typing, "AsyncAPIMessageDefinition", _typing.AsyncAPIMessageDefinitionStub)

    app = Litestar(plugins=[LitestarA2A(make_card(), StubHandler(), A2AConfig(include_in_schema=include_in_schema))])

    sse_handlers = (
        app.route_handler_method_map["/a2a"]["POST"],
        app.route_handler_method_map["/a2a/message:stream"]["POST"],
        app.route_handler_method_map["/a2a/tasks/{task_segment:str}"]["GET"],
    )
    unary_handlers = (
        app.route_handler_method_map["/.well-known/agent-card.json"]["GET"],
        app.route_handler_method_map["/a2a/message:send"]["POST"],
        app.route_handler_method_map["/a2a/tasks"]["GET"],
        app.route_handler_method_map["/a2a/extendedAgentCard"]["GET"],
    )

    assert all(_typing.ASYNCAPI_OPT_KEY not in handler.opt for handler in unary_handlers)

    if not include_in_schema:
        assert all(_typing.ASYNCAPI_OPT_KEY not in handler.opt for handler in sse_handlers)
        return

    operations = [handler.opt[_typing.ASYNCAPI_OPT_KEY].operations["send"] for handler in sse_handlers]
    assert len({op.title for op in operations}) == 3
    assert all(op.action == "send" and op.operation_id is None for op in operations)


def test_a2a_asyncapi_metadata_preserves_user_route_opt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify explicit A2AConfig(route_opt={'asyncapi': ...}) is preserved on SSE routes."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", True)
    monkeypatch.setattr(_typing, "AsyncAPIMetadata", _typing.AsyncAPIMetadataStub)
    monkeypatch.setattr(_typing, "AsyncAPIOperationDefinition", _typing.AsyncAPIOperationDefinitionStub)
    monkeypatch.setattr(_typing, "AsyncAPIMessageDefinition", _typing.AsyncAPIMessageDefinitionStub)

    custom_meta = {"custom": "a2a-asyncapi"}
    app = Litestar(
        plugins=[
            LitestarA2A(
                make_card(),
                StubHandler(),
                A2AConfig(include_in_schema=True, route_opt={_typing.ASYNCAPI_OPT_KEY: custom_meta}),
            )
        ]
    )

    assert app.route_handler_method_map["/a2a"]["POST"].opt[_typing.ASYNCAPI_OPT_KEY] == custom_meta
    assert app.route_handler_method_map["/a2a/message:stream"]["POST"].opt[_typing.ASYNCAPI_OPT_KEY] == custom_meta
    assert (
        app.route_handler_method_map["/a2a/tasks/{task_segment:str}"]["GET"].opt[_typing.ASYNCAPI_OPT_KEY]
        == custom_meta
    )


@pytest.mark.parametrize(
    ("uri", "policy", "should_accept"),
    [
        (
            "https://cdn.example.com/reports/q1.pdf",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            True,
        ),
        (
            "http://cdn.example.com/reports/q1.pdf",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "http://cdn.example.com/reports/q1.pdf",
            FileUriPolicy(allowed_schemes=("https", "http"), allowed_hosts=("cdn.example.com",)),
            True,
        ),
        (
            "file:///etc/passwd",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "data:text/plain,hi",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://user:pass@cdn.example.com/a",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://cdn.example.com/a/../secret",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://cdn.example.com/%2e%2e/secret",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://127.0.0.1/a",
            FileUriPolicy(allowed_hosts=("127.0.0.1",)),
            False,
        ),
        (
            "https://169.254.169.254/latest",
            FileUriPolicy(allowed_hosts=("169.254.169.254",)),
            False,
        ),
        (
            "https://[::ffff:127.0.0.1]/a",
            FileUriPolicy(allowed_hosts=("[::ffff:127.0.0.1]",)),
            False,
        ),
        (
            "https://cdn.example.com/a#x",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://evil.example.com/a",
            FileUriPolicy(allowed_hosts=("cdn.example.com",)),
            False,
        ),
        (
            "https://cdn.example.com/a",
            FileUriPolicy(),
            False,
        ),
        (
            "gs://my-bucket/reports/q1.pdf",
            FileUriPolicy(allowed_schemes=("gs",)),
            True,
        ),
        (
            "gs://my-bucket/%2e%2e/secret.pdf",
            FileUriPolicy(allowed_schemes=("gs",)),
            False,
        ),
        (
            "gs://other-bucket/reports/q1.pdf",
            FileUriPolicy(allowed_schemes=("gs",), allowed_hosts=("my-bucket",)),
            False,
        ),
        (
            "https://cdn.example.com/public/q1.pdf",
            FileUriPolicy(allowed_hosts=("cdn.example.com",), allowed_path_prefixes=("/public/",)),
            True,
        ),
        (
            "https://cdn.example.com/private/q1.pdf",
            FileUriPolicy(allowed_hosts=("cdn.example.com",), allowed_path_prefixes=("/public/",)),
            False,
        ),
    ],
)
def test_file_uri_policy_accepts_allowlisted_https_and_rejects_unsafe_uris(
    uri: str,
    policy: FileUriPolicy,
    should_accept: bool,
) -> None:
    """FileUriPolicy accepts allowlisted safe URIs and fails closed on unsafe schemes, traversal, userinfo, and SSRF."""
    if should_accept:
        assert validate_file_uri(uri, policy=policy) == uri
    else:
        with pytest.raises(FileUriPolicyError):
            validate_file_uri(uri, policy=policy)


@pytest.mark.parametrize("bad_max_tasks", [0, -1, True])
def test_a2a_config_validates_max_tasks(bad_max_tasks: Any) -> None:
    """A2AConfig and BoundedInMemoryTaskStore reject non-positive or boolean max_tasks."""
    with pytest.raises(ValueError, match="max_tasks"):
        A2AConfig(max_tasks=bad_max_tasks)
    with pytest.raises(ValueError, match="max_tasks"):
        BoundedInMemoryTaskStore(max_tasks=bad_max_tasks)


@pytest.mark.parametrize("bad_ttl", [0.0, -5.0, float("nan"), float("inf"), True])
def test_a2a_config_validates_max_tasks_and_task_ttl_seconds(bad_ttl: Any) -> None:
    """A2AConfig and BoundedInMemoryTaskStore reject non-positive, non-finite, or boolean TTLs."""
    with pytest.raises(ValueError, match="task_ttl_seconds"):
        A2AConfig(task_ttl_seconds=bad_ttl)
    with pytest.raises(ValueError, match="ttl_seconds"):
        BoundedInMemoryTaskStore(ttl_seconds=bad_ttl)


@pytest.mark.anyio
async def test_bounded_in_memory_task_store_evicts_lru_and_expired_per_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BoundedInMemoryTaskStore enforces per-owner LRU eviction, MRU refresh, delete, and TTL expiry."""
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)

    store = BoundedInMemoryTaskStore(max_tasks=2, ttl_seconds=10.0)
    owner_a_ctx = ServerCallContext(user=_LitestarUser({"id": "owner-a"}))
    owner_b_ctx = ServerCallContext(user=_LitestarUser({"id": "owner-b"}))

    task_a1 = Task(id="a-1", context_id="ctx-a", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
    task_a2 = Task(id="a-2", context_id="ctx-a", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
    task_a3 = Task(id="a-3", context_id="ctx-a", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
    task_b1 = Task(id="b-1", context_id="ctx-b", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

    await store.save(task_a1, owner_a_ctx)
    await store.save(task_a2, owner_a_ctx)
    await store.save(task_b1, owner_b_ctx)

    now = 102.0
    await store.save(task_a1, owner_a_ctx)
    await store.save(task_a3, owner_a_ctx)

    assert await store.get("a-2", owner_a_ctx) is None
    assert await store.get("a-1", owner_a_ctx) is not None
    assert await store.get("a-3", owner_a_ctx) is not None
    assert await store.get("b-1", owner_b_ctx) is not None

    await store.delete("a-1", owner_a_ctx)
    assert await store.get("a-1", owner_a_ctx) is None
    listed_after_delete = await store.list(ListTasksRequest(), owner_a_ctx)
    assert [task.id for task in listed_after_delete.tasks] == ["a-3"]

    now = 113.0
    assert await store.get("a-3", owner_a_ctx) is None
    assert await store.get("b-1", owner_b_ctx) is None
    listed_expired = await store.list(ListTasksRequest(), owner_a_ctx)
    assert list(listed_expired.tasks) == []


@pytest.mark.anyio
@pytest.mark.parametrize("transport_mode", ["jsonrpc", "rest"])
async def test_litestar_a2a_enforces_file_uri_policy_across_jsonrpc_and_rest(transport_mode: str) -> None:
    """LitestarA2A rejects unsafe inbound Part.url before invoking the executor and allows allowlisted HTTPS URLs."""

    class _RecordingExecutor(AgentExecutor):
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, context: Any, event_queue: Any) -> None:
            self.calls += 1
            await event_queue.enqueue_event(
                Message(message_id="exec-reply", role=Role.ROLE_AGENT, parts=[Part(text="ok")])
            )

        async def cancel(self, context: Any, event_queue: Any) -> None: ...

    executor = _RecordingExecutor()
    card = make_card()
    config = A2AConfig(
        file_uri_policy=FileUriPolicy(allowed_hosts=("files.example.com",)),
        max_tasks=16,
        task_ttl_seconds=120.0,
    )
    plugin = LitestarA2A(card, executor, config=config)
    assert isinstance(plugin.request_handler, DefaultRequestHandler)
    assert isinstance(plugin.request_handler.task_store, BoundedInMemoryTaskStore)

    app = Litestar(plugins=[plugin])
    unsafe_request = SendMessageRequest(
        message=Message(
            message_id="msg-unsafe",
            role=Role.ROLE_USER,
            parts=[Part(url="https://127.0.0.1/secret")],
        )
    )
    safe_request = SendMessageRequest(
        message=Message(
            message_id="msg-safe",
            role=Role.ROLE_USER,
            parts=[Part(url="https://files.example.com/report.pdf")],
        )
    )

    async with AsyncTestClient(app=app) as http_client:
        http_client.headers["A2A-Version"] = "1.0"
        if transport_mode == "jsonrpc":
            rpc_transport = JsonRpcTransport(http_client, card, "http://testserver.local/a2a")
            with pytest.raises(InvalidParamsError):
                await rpc_transport.send_message(unsafe_request)
            assert executor.calls == 0

            safe_response = await rpc_transport.send_message(safe_request)
            assert safe_response.message.message_id == "exec-reply"
            assert executor.calls == 1
        else:
            rest_transport = RestTransport(http_client, card, "http://testserver.local/a2a")
            with pytest.raises(InvalidParamsError):
                await rest_transport.send_message(unsafe_request)
            assert executor.calls == 0

            safe_response = await rest_transport.send_message(safe_request)
            assert safe_response.message.message_id == "exec-reply"
            assert executor.calls == 1


class _V03TaskExecutor(AgentExecutor):
    async def execute(self, context: Any, event_queue: Any) -> None:
        task_id = context.task_id or "task-v03"
        context_id = context.context_id or "ctx-v03"
        await event_queue.enqueue_event(
            Task(id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
        )
        await event_queue.enqueue_event(
            Task(
                id=task_id,
                context_id=context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                artifacts=[Artifact(artifact_id="art-1", parts=[Part(text="done")])],
            )
        )

    async def cancel(self, context: Any, event_queue: Any) -> None:
        task_id = context.task_id or "task-v03"
        context_id = context.context_id or "ctx-v03"
        await event_queue.enqueue_event(
            Task(id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_CANCELED))
        )


@pytest.mark.anyio
@pytest.mark.parametrize("version_header", [None, "0.3", "0.3.0"])
async def test_v03_compat_jsonrpc_and_rest_share_context_guards_auth_and_store(
    version_header: str | None,
) -> None:
    """A2A 0.3.0 JSON-RPC and REST share context_builder, guards, auth opt, extensions, and TaskStore with 1.0."""
    extension_uri = "https://example.com/extensions/trace"
    guard_hits = 0

    def require_token(connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler) -> None:
        nonlocal guard_hits
        guard_hits += 1
        if connection.headers.get("x-api-key") != "secret":
            raise PermissionDeniedException

    observed_tenants: list[str] = []

    async def enrich_context(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        del request
        observed_tenants.append(context.tenant)
        if extension_uri in context.requested_extensions:
            context.state["a2a_activated_extensions"] = {extension_uri}
        return context

    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri=extension_uri))
    card.supported_interfaces.append(
        AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
    )
    request_handler = DefaultRequestHandler(
        agent_executor=_V03TaskExecutor(),
        task_store=BoundedInMemoryTaskStore(),
        agent_card=card,
    )
    auth_policy = {"policy": "jwt"}
    config = A2AConfig(guards=[require_token], auth=auth_policy, context_builder=enrich_context)
    app = Litestar(plugins=[LitestarA2A(card, request_handler, config)])

    execution_handlers = [
        handler
        for path, methods in app.route_handler_method_map.items()
        if path.startswith("/a2a/{tenant:str}/")
        for method, handler in methods.items()
        if method != "OPTIONS"
    ]
    assert execution_handlers
    assert all(handler.opt.get("auth") == auth_policy for handler in execution_handlers)

    headers = {"x-api-key": "secret", "X-A2A-Tenant": "acme", "X-A2A-Extensions": extension_uri}
    if version_header is not None:
        headers["A2A-Version"] = version_header

    async with AsyncTestClient(app=app) as client:
        expected_ext = (200, extension_uri, extension_uri)
        v10_headers = {"x-api-key": "secret", "X-A2A-Tenant": "acme", "A2A-Version": "1.0"}
        denied = await client.post("/a2a/v1/message:send", headers={"A2A-Version": "0.3.0"}, json={})
        assert denied.status_code == 403

        send_resp = await client.post(
            "/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "req-1",
                "method": "message/send",
                "params": {"message": {"messageId": "m-1", "role": "user", "parts": [{"kind": "text", "text": "go"}]}},
            },
        )
        assert (
            send_resp.status_code,
            send_resp.headers["A2A-Extensions"],
            send_resp.headers["X-A2A-Extensions"],
        ) == expected_ext
        rpc_task_id = send_resp.json()["result"]["id"]

        v10_get = await client.get(f"/a2a/tasks/{rpc_task_id}", headers=v10_headers)
        assert (v10_get.status_code, v10_get.json()["id"]) == (200, rpc_task_id)

        rest_send = await client.post(
            "/a2a/v1/message:send",
            headers=headers,
            json={"message": {"messageId": "m-rest", "role": "ROLE_USER", "content": [{"text": "go"}]}},
        )
        assert (
            rest_send.status_code,
            rest_send.headers["A2A-Extensions"],
            rest_send.headers["X-A2A-Extensions"],
        ) == expected_ext
        rest_task_id = rest_send.json()["task"]["id"]

        v10_get_rest = await client.get(f"/a2a/tasks/{rest_task_id}", headers=v10_headers)
        assert (v10_get_rest.status_code, v10_get_rest.json()["id"]) == (200, rest_task_id)

        v03_get = await client.get(f"/a2a/v1/tasks/{rpc_task_id}", headers=headers)
        assert (
            v03_get.status_code,
            v03_get.headers["A2A-Extensions"],
            v03_get.headers["X-A2A-Extensions"],
        ) == expected_ext
        assert v03_get.json()["id"] == rpc_task_id

    assert guard_hits == 6
    assert observed_tenants == ["acme"] * 5


@pytest.mark.anyio
@pytest.mark.parametrize("transport_mode", ["jsonrpc", "rest"])
async def test_v03_compat_stream_preserves_extension_headers_across_delayed_events(transport_mode: str) -> None:
    """Streaming v0.3 responses capture A2A-Extensions and X-A2A-Extensions before suspending on later events."""
    extension_uri = "https://example.com/extensions/trace"

    async def enrich_context(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        del request
        if extension_uri in context.requested_extensions:
            context.state["a2a_activated_extensions"] = {extension_uri}
        return context

    class _DelayedStreamHandler(StubHandler):
        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            del params, context
            yield Task(id="task-stream", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
            await anyio.sleep(0.05)
            yield TaskStatusUpdateEvent(
                task_id="task-stream",
                context_id="ctx-1",
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )

    card = make_card()
    card.capabilities.extensions.append(AgentExtension(uri=extension_uri))
    card.supported_interfaces.append(
        AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
    )
    app = Litestar(
        plugins=[
            LitestarA2A(
                card,
                _DelayedStreamHandler(),
                A2AConfig(context_builder=enrich_context),
            )
        ]
    )

    url = "/a2a" if transport_mode == "jsonrpc" else "/a2a/v1/message:stream"
    body: dict[str, Any] = (
        {
            "jsonrpc": "2.0",
            "id": "s-1",
            "method": "message/stream",
            "params": {"message": {"messageId": "m-s", "role": "user", "parts": [{"kind": "text", "text": "go"}]}},
        }
        if transport_mode == "jsonrpc"
        else {"message": {"messageId": "m-s", "role": "ROLE_USER", "content": [{"text": "go"}]}}
    )
    headers = {"A2A-Version": "0.3.0", "X-A2A-Extensions": extension_uri}

    async with AsyncTestClient(app=app) as client:
        resp = await client.post(url, headers=headers, json=body)

    assert resp.status_code == 200
    assert resp.headers["A2A-Extensions"] == extension_uri
    assert resp.headers["X-A2A-Extensions"] == extension_uri
    data_lines = [line for line in resp.text.splitlines() if line.startswith("data:")]
    assert len(data_lines) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("headers", "body", "expected_code", "expected_fragment"),
    [
        (
            {"A2A-Version": "0.3.0"},
            {
                "jsonrpc": "2.0",
                "id": "req-unsafe",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "m-unsafe",
                        "role": "user",
                        "parts": [{"kind": "file", "file": {"uri": "https://127.0.0.1/secret"}}],
                    }
                },
            },
            -32602,
            "allowed_hosts",
        ),
        (
            {"A2A-Version": "0.3.0"},
            {
                "jsonrpc": "2.0",
                "id": "req-bad-b64",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "m-b64",
                        "role": "user",
                        "parts": [{"kind": "file", "file": {"bytes": "!!!not-base64!!!"}}],
                    }
                },
            },
            -32602,
            None,
        ),
        (
            {"A2A-Version": "1.0"},
            {
                "jsonrpc": "2.0",
                "id": "req-mismatch",
                "method": "message/send",
                "params": {"message": {"messageId": "m-2", "role": "user", "parts": [{"kind": "text", "text": "no"}]}},
            },
            -32009,
            None,
        ),
        ({"A2A-Version": "0.3.0"}, send_payload("SendMessage"), -32009, None),
        ({}, send_payload("SendMessage"), -32009, None),
        (
            {"A2A-Version": "0.3.0"},
            {"jsonrpc": "2.0", "id": "req-unk", "method": "nope/method", "params": {}},
            -32601,
            None,
        ),
        (
            {},
            {"jsonrpc": "2.0", "id": "req-no-hdr", "method": "tasks/list", "params": {}},
            -32601,
            None,
        ),
        (
            {"A2A-Version": "  "},
            {"jsonrpc": "2.0", "id": "req-blank", "method": "tasks/get", "params": {"id": "t1"}},
            -32001,
            None,
        ),
    ],
)
async def test_v03_compat_rejects_unsafe_uris_mismatched_versions_and_unknown_methods(
    headers: dict[str, str],
    body: dict[str, Any],
    expected_code: int,
    expected_fragment: str | None,
) -> None:
    """A2A 0.3.0 enforces FileUriPolicy, strict version headers, and method lookup."""
    handler = StubHandler()
    config = A2AConfig(file_uri_policy=FileUriPolicy(allowed_hosts=("files.example.com",)))
    app = Litestar(plugins=[LitestarA2A(make_card(), handler, config)])
    async with AsyncTestClient(app=app) as client:
        resp = await client.post("/a2a", headers=headers, json=body)
    error = resp.json()["error"]
    assert error["code"] == expected_code
    if expected_fragment is not None:
        assert expected_fragment in error["message"]
    assert handler.contexts == []


@pytest.mark.anyio
async def test_v03_compat_stream_midstream_errors_and_not_found_mapping() -> None:
    """Mid-stream and unary errors preserve typed A2AError on v0.3 JSON-RPC and SSE error framing on REST."""

    class _FailingStreamHandler(StubHandler):
        async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
            del params, context
            raise TaskNotFoundError

        async def on_message_send_stream(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            del params, context
            yield Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
            raise TaskNotFoundError

    card = make_card()
    card.supported_interfaces.append(
        AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
    )
    app = Litestar(plugins=[LitestarA2A(card, _FailingStreamHandler())])
    req = SendMessageRequest(message=Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="hi")]))

    async with AsyncTestClient(app=app) as client:
        rpc_transport = CompatJsonRpcTransport(client, card, "http://testserver.local/a2a")
        with pytest.raises(TaskNotFoundError):
            _ = [event async for event in rpc_transport.send_message_streaming(req)]

        rest_transport = CompatRestTransport(client, card, "http://testserver.local/a2a")
        with pytest.raises(A2AClientError):
            _ = [event async for event in rest_transport.send_message_streaming(req)]

        raw_rest = await client.post(
            "/a2a/v1/message:stream",
            headers={"A2A-Version": "0.3.0"},
            json={"message": {"messageId": "m-1", "role": "ROLE_USER", "content": [{"text": "hi"}]}},
        )
        assert "event: error" in raw_rest.text

        rpc_missing = await client.post(
            "/a2a",
            headers={"A2A-Version": "0.3.0"},
            json={"jsonrpc": "2.0", "id": "nf-1", "method": "tasks/get", "params": {"id": "missing"}},
        )
        assert rpc_missing.json()["error"]["code"] == -32001

        rest_missing = await client.get("/a2a/v1/tasks/missing", headers={"A2A-Version": "0.3.0"})
        assert rest_missing.status_code == 404

        rest_unknown_post = await client.post("/a2a/v1/tasks/abc", headers={"A2A-Version": "0.3.0"}, json={})
        assert rest_unknown_post.status_code == 404

        rest_post_subscribe = await client.post(
            "/a2a/v1/tasks/task-1:subscribe", headers={"A2A-Version": "0.3.0"}, json={}
        )
        assert rest_post_subscribe.status_code == 200
        assert "task-1" in rest_post_subscribe.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        (b"", None),
        (b"{}", "message"),
        (b"{not-json", None),
        (
            json.dumps(
                {
                    "message": {
                        "messageId": "m-bad",
                        "role": "ROLE_USER",
                        "content": [{"file": {"fileWithUri": "https://127.0.0.1/secret"}}],
                    }
                }
            ).encode(),
            "allowed_hosts",
        ),
    ],
)
async def test_v03_compat_rest_send_rejects_invalid_payloads(
    content: bytes,
    expected_fragment: str | None,
) -> None:
    """v0.3 REST message:send rejects empty, missing-message, malformed, and unsafe-URI payloads with 400."""
    handler = StubHandler()
    config = A2AConfig(file_uri_policy=FileUriPolicy(allowed_hosts=("files.example.com",)))
    app = Litestar(plugins=[LitestarA2A(make_card(), handler, config)])

    async with AsyncTestClient(app=app) as client:
        resp = await client.post(
            "/a2a/v1/message:send",
            headers={"A2A-Version": "0.3.0", "content-type": "application/json"},
            content=content,
        )

    assert resp.status_code == 400
    if expected_fragment is not None:
        assert expected_fragment in resp.text
    assert handler.contexts == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("http_method", "path", "body"),
    [
        (
            "POST",
            "/a2a/v1/message:send",
            {"message": {"messageId": "m-1", "role": "ROLE_USER", "content": [{"text": "x"}]}},
        ),
        ("GET", "/a2a/v1/tasks/t1", None),
        ("POST", "/a2a/v1/tasks/t1:subscribe", {}),
    ],
)
async def test_v03_compat_rest_internal_value_errors_return_500_without_leaking(
    http_method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    """Internal ValueError exceptions on v0.3 REST routes return HTTP 500 INTERNAL without leaking details."""
    secret_msg = "secret internal boom"

    class _ValueErrorHandler(StubHandler):
        async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
            del params, context
            raise ValueError(secret_msg)

        async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
            del params, context
            raise ValueError(secret_msg)

        async def on_subscribe_to_task(
            self, params: Any, context: ServerCallContext | None = None
        ) -> AsyncGenerator[Any, None]:
            del context
            if params is not None:
                raise ValueError(secret_msg)
            yield None

    app = Litestar(plugins=[LitestarA2A(make_card(), _ValueErrorHandler())])
    async with AsyncTestClient(app=app) as client:
        resp = await client.request(http_method, path, headers={"A2A-Version": "0.3.0"}, json=body)

    assert resp.status_code == 500
    assert resp.json()["error"]["status"] == "INTERNAL"
    assert secret_msg not in resp.text


@pytest.mark.anyio
async def test_v03_compat_rest_invalid_extension_activation_returns_500() -> None:
    """Invalid context_builder extension activation on v0.3 REST returns HTTP 500 INTERNAL."""

    def bad_context(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        del request
        context.state["a2a_activated_extensions"] = {"https://example.com/not-advertised"}
        return context

    app = Litestar(
        plugins=[
            LitestarA2A(
                make_card(),
                StubHandler(),
                A2AConfig(context_builder=bad_context),
            )
        ]
    )
    async with AsyncTestClient(app=app) as client:
        resp = await client.post(
            "/a2a/v1/message:send",
            headers={"A2A-Version": "0.3.0"},
            json={"message": {"messageId": "m-1", "role": "ROLE_USER", "content": [{"text": "x"}]}},
        )

    assert resp.status_code == 500
    assert resp.json()["error"]["status"] == "INTERNAL"


@pytest.mark.anyio
@pytest.mark.parametrize("transport_mode", ["jsonrpc", "rest"])
async def test_v03_compat_sdk_client_round_trip(transport_mode: str) -> None:
    """Official a2a.compat.v0_3 JSON-RPC and REST transports interoperate across unary, streaming, push, and card."""
    card = make_card()
    card.capabilities.push_notifications = True
    card.supported_interfaces.append(
        AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
    )

    class _PushStubHandler(StubHandler):
        def __init__(self) -> None:
            super().__init__()
            self.configs: dict[str, TaskPushNotificationConfig] = {}

        async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
            return Task(id=params.id, context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

        async def on_cancel_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
            return Task(id=params.id, context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_CANCELED))

        async def on_create_task_push_notification_config(
            self, params: Any, context: ServerCallContext | None = None
        ) -> Any:
            config_id = params.id or params.task_id
            saved = TaskPushNotificationConfig(
                task_id=params.task_id,
                id=config_id,
                url=params.url,
                token=params.token,
            )
            self.configs[config_id] = saved
            return saved

        async def on_get_task_push_notification_config(
            self, params: Any, context: ServerCallContext | None = None
        ) -> Any:
            found = self.configs.get(params.id)
            if found is None:
                raise TaskNotFoundError
            return found

        async def on_list_task_push_notification_configs(
            self, params: Any, context: ServerCallContext | None = None
        ) -> Any:
            matching = [cfg for cfg in self.configs.values() if cfg.task_id == params.task_id]
            return ListTaskPushNotificationConfigsResponse(configs=matching)

        async def on_delete_task_push_notification_config(
            self, params: Any, context: ServerCallContext | None = None
        ) -> Any:
            self.configs.pop(params.id, None)

    handler = _PushStubHandler()
    app = Litestar(plugins=[LitestarA2A(card, handler)])

    async with AsyncTestClient(app=app) as http_client:
        transport: Any = (
            CompatJsonRpcTransport(http_client, card, "http://testserver.local/a2a")
            if transport_mode == "jsonrpc"
            else CompatRestTransport(http_client, card, "http://testserver.local/a2a")
        )
        sent = await transport.send_message(
            SendMessageRequest(message=Message(message_id="c-1", role=Role.ROLE_USER, parts=[Part(text="hello")]))
        )
        assert sent.message.message_id == "reply"

        events = [
            event.WhichOneof("payload")
            async for event in transport.send_message_streaming(
                SendMessageRequest(message=Message(message_id="c-2", role=Role.ROLE_USER, parts=[Part(text="stream")]))
            )
        ]
        assert events == ["task", "status_update"]

        fetched = await transport.get_task(GetTaskRequest(id="task-9"))
        assert fetched.id == "task-9"
        cancelled = await transport.cancel_task(CancelTaskRequest(id="task-9"))
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        sub_events = [
            event.WhichOneof("payload") async for event in transport.subscribe(SubscribeToTaskRequest(id="task-9"))
        ]
        assert sub_events == ["task"]

        created_cfg = await transport.create_task_push_notification_config(
            TaskPushNotificationConfig(task_id="task-9", id="cfg-1", url="https://hooks.example.com/a2a")
        )
        assert created_cfg.url == "https://hooks.example.com/a2a"
        got_cfg = await transport.get_task_push_notification_config(
            GetTaskPushNotificationConfigRequest(task_id="task-9", id="cfg-1")
        )
        assert got_cfg.id == "cfg-1"
        listed_cfg = await transport.list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(task_id="task-9")
        )
        assert len(listed_cfg.configs) == 1
        await transport.delete_task_push_notification_config(
            DeleteTaskPushNotificationConfigRequest(task_id="task-9", id="cfg-1")
        )
        assert handler.configs == {}

        extended = await transport.get_extended_agent_card(GetExtendedAgentCardRequest())
        assert extended.name == "Test agent"

        tenant_v10 = await http_client.post(
            "/a2a/acme/message:send",
            headers={"A2A-Version": "1.0"},
            json={"message": {"messageId": "t-1", "role": "ROLE_USER", "parts": [{"text": "tenant"}]}},
        )
        assert tenant_v10.status_code == 200


def make_dual_transport_card() -> AgentCard:
    card = make_card()
    card.supported_interfaces.append(
        AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
    )
    return card


async def fetch_card(card: AgentCard, config: A2AConfig | None = None) -> dict[str, Any]:
    async with AsyncTestClient(app=Litestar(plugins=[LitestarA2A(card, StubHandler(), config)])) as client:
        payload: dict[str, Any] = (await client.get("/.well-known/agent-card.json")).json()
    return payload


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enable_http_json", "additional_transports"),
    [(True, ["HTTP+JSON"]), (False, [])],
)
async def test_agent_card_adds_0_3_fields_without_changing_the_1_0_card(
    enable_http_json: bool, additional_transports: list[str]
) -> None:
    """0.3 clients can parse the card, and 1.0 clients read exactly the configured card."""
    card = make_dual_transport_card()
    card.security_schemes["key"].api_key_security_scheme.name = "X-Key"
    card.security_schemes["key"].api_key_security_scheme.location = "header"
    card.security_requirements.add().schemes["key"].SetInParent()

    payload = await fetch_card(card, A2AConfig(enable_http_json=enable_http_json))

    legacy = types_v03.AgentCard.model_validate(payload)
    assert (legacy.protocol_version, legacy.url, legacy.preferred_transport) == (
        "0.3.0",
        "https://example.com/a2a",
        "JSONRPC",
    )
    assert [item.transport for item in legacy.additional_interfaces or []] == additional_transports
    assert legacy.security == [{"key": []}]
    assert payload["supportedInterfaces"] == MessageToDict(card)["supportedInterfaces"]
    assert parse_agent_card(payload) == card


@pytest.mark.anyio
@pytest.mark.parametrize("declared", ["0.3", "0.3.0"])
async def test_agent_card_uses_a_declared_0_3_interface(declared: str) -> None:
    """A 0.3 interface already on the card supplies the 0.3 URL instead of a copy of the 1.0 one."""
    card = make_card()
    card.supported_interfaces.append(
        AgentInterface(url="https://legacy.example.com/a2a", protocol_binding="JSONRPC", protocol_version=declared)
    )

    payload = await fetch_card(card)

    assert (payload["protocolVersion"], payload["url"]) == ("0.3.0", "https://legacy.example.com/a2a")
    assert "additionalInterfaces" not in payload
    assert [item["protocolVersion"] for item in payload["supportedInterfaces"]] == ["1.0", declared]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("other", "enable_http_json"),
    [
        (AgentInterface(url="https://other.example.com/rpc", protocol_binding="JSONRPC", protocol_version="1.0"), True),
        (AgentInterface(url="https://grpc.example.com", protocol_binding="GRPC", protocol_version="1.0"), False),
    ],
)
async def test_agent_card_points_0_3_clients_at_a_url_this_plugin_serves(
    other: AgentInterface, enable_http_json: bool
) -> None:
    """Interfaces hosted elsewhere are not advertised to 0.3 clients."""
    card = make_card()
    card.supported_interfaces.insert(0, other)

    payload = await fetch_card(card, A2AConfig(enable_http_json=enable_http_json))

    assert (payload["url"], payload["preferredTransport"]) == ("https://example.com/a2a", "JSONRPC")
    assert "additionalInterfaces" not in payload
    assert parse_agent_card(payload) == card


@pytest.mark.anyio
@pytest.mark.parametrize("history_length", ["99999999999", "many"])
async def test_0_3_task_lookup_rejects_an_invalid_history_length(history_length: str) -> None:
    """A `historyLength` that cannot be used is a client error in both 0.3 transports."""
    headers = {"A2A-Version": "0.3"}
    async with AsyncTestClient(app=Litestar(plugins=[LitestarA2A(make_card(), StubHandler())])) as client:
        rest = await client.get(f"/a2a/v1/tasks/task-1?historyLength={history_length}", headers=headers)
        value = int(history_length) if history_length.isdigit() else history_length
        params = {"id": "task-1", "historyLength": value}
        rpc = await client.post(
            "/a2a", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": params}
        )

    assert rest.status_code == 400
    assert rpc.json()["error"]["code"] == -32602


@pytest.mark.anyio
async def test_agent_card_with_only_required_interface_is_served() -> None:
    """A card with no optional metadata still renders for both versions."""
    card = AgentCard(
        name="Minimal",
        supported_interfaces=[
            AgentInterface(url="https://example.com/a2a", protocol_binding="HTTP+JSON", protocol_version="1.0")
        ],
    )

    payload = await fetch_card(card, A2AConfig(enable_http_json=False))

    assert types_v03.AgentCard.model_validate(payload).preferred_transport == "JSONRPC"
    assert parse_agent_card(payload).name == "Minimal"


@pytest.mark.anyio
async def test_signed_agent_card_stays_valid() -> None:
    """Adding the 0.3 fields does not invalidate an existing card signature."""
    signing = pytest.importorskip("a2a.utils.signing")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    key = ec.generate_private_key(ec.SECP256R1())
    sign = signing.create_agent_card_signer(key, {"alg": "ES256", "kid": "k", "jku": None, "typ": "JOSE"})
    verify = signing.create_signature_verifier(lambda _kid, _jku: key.public_key(), ["ES256"])

    verify(parse_agent_card(await fetch_card(sign(make_dual_transport_card()))))


class RecordingHandler(StubHandler):
    """Record the operation name and tenant each request handler call receives."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []

    def record(self, context: ServerCallContext | None) -> None:
        assert context is not None
        self.calls.append((context.state["method"], context.tenant))

    async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return await super().on_message_send(params, context)

    async def on_message_send_stream(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        self.record(context)
        async for event in super().on_message_send_stream(params, context):
            yield event

    async def on_subscribe_to_task(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        self.record(context)
        async for event in super().on_subscribe_to_task(params, context):
            yield event

    async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return Task(id=params.id, context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

    async def on_cancel_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return Task(id=params.id, context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_CANCELED))

    async def on_list_tasks(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return ListTasksResponse()

    async def on_create_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        self.record(context)
        return params

    async def on_get_task_push_notification_config(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return TaskPushNotificationConfig(task_id=params.task_id, id=params.id, url="https://hooks.example.com")

    async def on_list_task_push_notification_configs(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        self.record(context)
        return ListTaskPushNotificationConfigsResponse()

    async def on_delete_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        self.record(context)

    async def on_get_extended_agent_card(self, params: Any, context: ServerCallContext | None = None) -> Any:
        self.record(context)
        return await super().on_get_extended_agent_card(params, context)


V03_RPC_MESSAGE = {"message": {"messageId": "m", "role": "user", "parts": [{"kind": "text", "text": "hi"}]}}
V03_REST_MESSAGE = {"message": {"messageId": "m", "role": "ROLE_USER", "content": [{"text": "hi"}]}}
V03_PUSH_CONFIG = {"config": {"pushNotificationConfig": {"id": "c1", "url": "https://hooks.example.com"}}}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "params", "expected"),
    [
        ("message/send", V03_RPC_MESSAGE, "SendMessage"),
        ("message/stream", V03_RPC_MESSAGE, "SendStreamingMessage"),
        ("tasks/get", {"id": "t1"}, "GetTask"),
        ("tasks/cancel", {"id": "t1"}, "CancelTask"),
        ("tasks/resubscribe", {"id": "t1"}, "SubscribeToTask"),
        (
            "tasks/pushNotificationConfig/set",
            {"taskId": "t1", "pushNotificationConfig": {"url": "https://hooks.example.com"}},
            "CreateTaskPushNotificationConfig",
        ),
        (
            "tasks/pushNotificationConfig/get",
            {"id": "t1", "pushNotificationConfigId": "c1"},
            "GetTaskPushNotificationConfig",
        ),
        ("tasks/pushNotificationConfig/list", {"id": "t1"}, "ListTaskPushNotificationConfigs"),
        (
            "tasks/pushNotificationConfig/delete",
            {"id": "t1", "pushNotificationConfigId": "c1"},
            "DeleteTaskPushNotificationConfig",
        ),
        ("agent/getAuthenticatedExtendedCard", {}, "GetExtendedAgentCard"),
    ],
)
async def test_0_3_jsonrpc_methods_use_1_0_operation_names(method: str, params: dict[str, Any], expected: str) -> None:
    """Handlers and context builders see one operation name for both protocol versions."""
    handler = RecordingHandler()
    app = Litestar(plugins=[LitestarA2A(make_card(), handler)])
    async with AsyncTestClient(app=app) as client:
        response = await client.post(
            "/a2a",
            headers={"A2A-Version": "0.3", "X-A2A-Tenant": "acme"},
            json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
        )

    assert response.status_code == 200
    assert '"error"' not in response.text
    assert handler.calls == [(expected, "acme")]


@pytest.mark.anyio
@pytest.mark.parametrize("version", [None, "", "0.3", "0.3.0"])
@pytest.mark.parametrize(
    ("http_method", "path", "body", "expected"),
    [
        ("POST", "message:send", V03_REST_MESSAGE, "SendMessage"),
        ("POST", "message:stream", V03_REST_MESSAGE, "SendStreamingMessage"),
        ("GET", "tasks/t1", None, "GetTask"),
        ("POST", "tasks/t1:cancel", None, "CancelTask"),
        ("GET", "tasks/t1:subscribe", None, "SubscribeToTask"),
        ("POST", "tasks/t1:subscribe", {}, "SubscribeToTask"),
        ("POST", "tasks/t1/pushNotificationConfigs", V03_PUSH_CONFIG, "CreateTaskPushNotificationConfig"),
        ("GET", "tasks/t1/pushNotificationConfigs", None, "ListTaskPushNotificationConfigs"),
        ("GET", "tasks/t1/pushNotificationConfigs/c1", None, "GetTaskPushNotificationConfig"),
        ("DELETE", "tasks/t1/pushNotificationConfigs/c1", None, "DeleteTaskPushNotificationConfig"),
        ("GET", "card", None, "GetExtendedAgentCard"),
    ],
)
async def test_0_3_rest_routes_use_1_0_operation_names_and_header_tenant(
    http_method: str, path: str, body: dict[str, Any] | None, expected: str, version: str | None
) -> None:
    """The `v1` path segment selects the 0.3 routes and is never treated as a tenant."""
    handler = RecordingHandler()
    app = Litestar(plugins=[LitestarA2A(make_dual_transport_card(), handler)])
    headers = {"X-A2A-Tenant": "acme"} if version is None else {"X-A2A-Tenant": "acme", "A2A-Version": version}
    async with AsyncTestClient(app=app) as client:
        response = await client.request(http_method, f"/a2a/v1/{path}", headers=headers, json=body)

    assert response.status_code == 200, response.text
    assert handler.calls == [(expected, "acme")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("http_method", "path", "body", "expected"),
    [
        ("POST", "", send_payload(), "SendMessage"),
        ("POST", "/message:send", send_payload()["params"], "SendMessage"),
        ("POST", "/message:stream", send_payload()["params"], "SendStreamingMessage"),
        ("GET", "/tasks", None, "ListTasks"),
        ("GET", "/tasks/t1", None, "GetTask"),
        ("POST", "/tasks/t1:cancel", None, "CancelTask"),
        ("GET", "/tasks/t1:subscribe", None, "SubscribeToTask"),
        (
            "POST",
            "/tasks/t1/pushNotificationConfigs",
            {"id": "c1", "url": "https://hooks.example.com"},
            "CreateTaskPushNotificationConfig",
        ),
        ("GET", "/tasks/t1/pushNotificationConfigs", None, "ListTaskPushNotificationConfigs"),
        ("GET", "/tasks/t1/pushNotificationConfigs/c1", None, "GetTaskPushNotificationConfig"),
        ("DELETE", "/tasks/t1/pushNotificationConfigs/c1", None, "DeleteTaskPushNotificationConfig"),
        ("GET", "/extendedAgentCard", None, "GetExtendedAgentCard"),
    ],
)
async def test_tenant_named_v1_keeps_every_1_0_route(
    http_method: str, path: str, body: dict[str, Any] | None, expected: str
) -> None:
    """Requests for A2A 1.0 treat `v1` like any other tenant name."""
    handler = RecordingHandler()
    app = Litestar(plugins=[LitestarA2A(make_dual_transport_card(), handler)])
    async with AsyncTestClient(app=app) as client:
        response = await client.request(http_method, f"/a2a/v1{path}", headers={"A2A-Version": "1.0"}, json=body)

    assert response.status_code == 200, response.text
    assert '"error"' not in response.text
    assert handler.calls == [(expected, "v1")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "version", "status"),
    [("/a2a/v1/card", "1.0", 404), ("/a2a/acme/card", "0.3", 404), ("/a2a/v1/tasks", "0.3", 400)],
)
async def test_0_3_only_and_1_0_only_paths_reject_the_other_version(path: str, version: str, status: int) -> None:
    """Each version only reaches the REST paths its specification defines."""
    handler = RecordingHandler()
    app = Litestar(plugins=[LitestarA2A(make_dual_transport_card(), handler)])
    async with AsyncTestClient(app=app) as client:
        response = await client.get(path, headers={"A2A-Version": version})

    assert response.status_code == status
    assert handler.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "version", "body"),
    [
        ("/a2a", "1.0", {"jsonrpc": "2.0", "id": 1, "method": "CancelTask", "params": {"id": "t1"}}),
        ("/a2a", "0.3", {"jsonrpc": "2.0", "id": 1, "method": "tasks/cancel", "params": {"id": "t1"}}),
        ("/a2a/tasks/t1:cancel", "1.0", {}),
        ("/a2a/v1/tasks/t1:cancel", "0.3", {}),
    ],
)
async def test_context_builder_rule_blocks_an_operation_in_both_versions(
    path: str, version: str, body: dict[str, Any]
) -> None:
    """A permission rule written for a 1.0 operation also covers its 0.3 equivalent."""

    def deny_cancel(request: Request[Any, Any, Any], context: ServerCallContext) -> ServerCallContext:
        del request
        if context.state["method"] == "CancelTask":
            raise PermissionDeniedException
        return context

    handler = RecordingHandler()
    plugin = LitestarA2A(make_dual_transport_card(), handler, A2AConfig(context_builder=deny_cancel))
    async with AsyncTestClient(app=Litestar(plugins=[plugin])) as client:
        response = await client.post(path, headers={"A2A-Version": version}, json=body)

    assert response.status_code == 403
    assert handler.calls == []

"""Litestar-native HTTP transport for the official A2A SDK contracts."""

import hashlib
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import aclosing, asynccontextmanager
from inspect import isawaitable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, get_args
from urllib.parse import urlparse

import anyio
from a2a.auth.user import User
from a2a.compat.v0_3 import a2a_v0_3_pb2, conversions
from a2a.compat.v0_3 import proto_utils as v03_proto_utils
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.request_handler import RequestHandler03
from a2a.compat.v0_3.rest_handler import REST03Handler
from a2a.extensions.common import HTTP_EXTENSION_HEADER
from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.jsonrpc_models import (
    InternalError,
    InvalidParamsError,
    InvalidRequestError,
    JSONParseError,
    JSONRPCError,
    MethodNotFoundError,
)
from a2a.server.owner_resolver import resolve_user_scope
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict, build_error_response
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import (
    AgentCard,
    AgentInterface,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    SendMessageRequest,
    SendMessageResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils import constants, proto_utils
from a2a.utils.error_handlers import build_rest_error_payload
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    A2AError,
    ExtensionSupportRequiredError,
    TaskNotFoundError,
    UnsupportedOperationError,
    VersionNotSupportedError,
)
from a2a.utils.errors import InternalError as RestInternalError
from a2a.utils.errors import InvalidParamsError as A2AInvalidParamsError
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError  # type: ignore[import-untyped]
from litestar import Litestar, MediaType, Request, Response, delete, get, post, route
from litestar.exceptions import HTTPException, SerializationException
from litestar.params import FromPath  # noqa: TC002
from litestar.plugins import InitPlugin
from litestar.response import ServerSentEvent, ServerSentEventMessage
from litestar.status_codes import HTTP_204_NO_CONTENT, HTTP_304_NOT_MODIFIED, HTTP_404_NOT_FOUND

from litestar_mcp._compat import iter_route_paths
from litestar_mcp.a2a.a2ui import (
    A2UI_A2A_EXTENSION,
    X_A2A_EXTENSION_HEADER,
    attach_a2ui_extension,
    extract_a2a_a2ui_capabilities,
    extract_a2a_a2ui_data_model,
    parse_a2a_extension_headers,
)
from litestar_mcp.a2a.config import A2AConfig
from litestar_mcp.a2a.file_uri_policy import FileUriPolicyError, validate_message_file_uris
from litestar_mcp.a2a.telemetry import build_a2a_plugins, traces_a2a_requests
from litestar_mcp.core import _typing
from litestar_mcp.core._asyncapi import A2AAsyncAPIKind, build_a2a_sse_metadata
from litestar_mcp.core._streaming import StreamCleanupMiddleware, prefetch_stream, start_stream
from litestar_mcp.core.serialization import to_json

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

    from a2a.server.owner_resolver import OwnerResolver
    from a2a.server.request_handlers import RequestHandler
    from a2a.types import ListTasksResponse
    from anyio.streams.memory import MemoryObjectSendStream
    from litestar.config.app import AppConfig

logger = logging.getLogger(__name__)
_MISSING_ID = object()
_PROTOCOL_VERSION_0_3_0 = "0.3.0"
_INTERNAL_ERROR_CODE = -32603
_VERSION_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?")
_V03_JSONRPC_METHODS: "dict[str, tuple[str, type[Any], str]]" = {
    "message/send": ("SendMessage", types_v03.SendMessageRequest, "on_message_send"),
    "message/stream": ("SendStreamingMessage", types_v03.SendStreamingMessageRequest, "on_message_send_stream"),
    "tasks/get": ("GetTask", types_v03.GetTaskRequest, "on_get_task"),
    "tasks/cancel": ("CancelTask", types_v03.CancelTaskRequest, "on_cancel_task"),
    "tasks/resubscribe": ("SubscribeToTask", types_v03.TaskResubscriptionRequest, "on_subscribe_to_task"),
    "tasks/pushNotificationConfig/set": (
        "CreateTaskPushNotificationConfig",
        types_v03.SetTaskPushNotificationConfigRequest,
        "on_create_task_push_notification_config",
    ),
    "tasks/pushNotificationConfig/get": (
        "GetTaskPushNotificationConfig",
        types_v03.GetTaskPushNotificationConfigRequest,
        "on_get_task_push_notification_config",
    ),
    "tasks/pushNotificationConfig/list": (
        "ListTaskPushNotificationConfigs",
        types_v03.ListTaskPushNotificationConfigRequest,
        "on_list_task_push_notification_configs",
    ),
    "tasks/pushNotificationConfig/delete": (
        "DeleteTaskPushNotificationConfig",
        types_v03.DeleteTaskPushNotificationConfigRequest,
        "on_delete_task_push_notification_config",
    ),
    "agent/getAuthenticatedExtendedCard": (
        "GetExtendedAgentCard",
        types_v03.GetAuthenticatedExtendedCardRequest,
        "on_get_extended_agent_card",
    ),
}
"""A2A 0.3 JSON-RPC method names mapped to their 1.0 name, request type, and `RequestHandler03` method."""
_V03_REST_METHODS = {
    "SendMessage": "on_message_send",
    "GetTask": "on_get_task",
    "CancelTask": "on_cancel_task",
    "CreateTaskPushNotificationConfig": "set_push_notification",
    "GetTaskPushNotificationConfig": "get_push_notification",
    "ListTaskPushNotificationConfigs": "list_push_notifications",
    "DeleteTaskPushNotificationConfig": "delete_push_notification",
}
"""Non-streaming A2A 1.0 operation names mapped to their `REST03Handler` method."""
_V03_ERROR_CODES = frozenset(
    int(cls.model_fields["code"].default) for cls in get_args(types_v03.A2AError.model_fields["root"].annotation)
)
_SEND_METHODS = frozenset({"SendMessage", "SendStreamingMessage"})
_STREAMING_METHODS = frozenset({"SendStreamingMessage", "SubscribeToTask"})


def _message_to_dict(message: "Any", **kwargs: "Any") -> "dict[str, Any]":
    return cast("dict[str, Any]", MessageToDict(message, **kwargs))


def _success_response(request_id: "str | int | float | None", result: "Any") -> "dict[str, Any]":
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _sse_data(payload: "dict[str, Any]") -> "str":
    return to_json(payload)


class _LitestarUser(User):
    def __init__(self, value: "Any") -> "None":
        self.value = value

    @property
    def is_authenticated(self) -> "bool":
        flag = (
            self.value.get("is_authenticated")
            if isinstance(self.value, Mapping)
            else getattr(self.value, "is_authenticated", None)
        )
        if isinstance(flag, bool):
            return flag
        return self.value is not None

    @property
    def user_name(self) -> "str":
        for name in ("id", "sub", "username"):
            value = self.value.get(name) if isinstance(self.value, Mapping) else getattr(self.value, name, None)
            if value is not None:
                text = str(value).strip()
                if text:
                    return text
        return ""


def _header_values(request: "Request[Any, Any, Any]", name: "str") -> "list[str]":
    return list(request.headers.getall(name)) if name in request.headers else []


def _requested_extensions_for_request(request: "Request[Any, Any, Any]") -> "set[str]":
    """Parse requested A2A extension URIs from both `A2A-Extensions` and `X-A2A-Extensions` headers."""
    values = [
        *_header_values(request, HTTP_EXTENSION_HEADER),
        *_header_values(request, X_A2A_EXTENSION_HEADER),
    ]
    return parse_a2a_extension_headers(values)


def _default_context_builder(request: "Request[Any, Any, Any]") -> "ServerCallContext":
    scope = request.scope
    headers = dict(request.headers)
    litestar_state = scope.get("state", {})
    return ServerCallContext(
        state={"auth": scope.get("auth"), "headers": headers, "litestar_state": litestar_state},
        user=_LitestarUser(scope.get("user")),
        requested_extensions=_requested_extensions_for_request(request),
    )


def _is_version_1_0(version: "str") -> "bool":
    match = _VERSION_PATTERN.fullmatch(version)
    return match is not None and match.group(1, 2) == ("1", "0")


def _is_version_0_3(version: "str") -> "bool":
    match = _VERSION_PATTERN.fullmatch(version)
    return match is not None and match.group(1, 2) == ("0", "3")


def _requested_version(request: "Request[Any, Any, Any]") -> "str":
    """Return the requested A2A version, treating a missing or blank header as 0.3 per the A2A specification."""
    values = {value.strip(" \t") for value in _header_values(request, constants.VERSION_HEADER)} - {""}
    if len(values) > 1:
        raise VersionNotSupportedError(message=f"Conflicting {constants.VERSION_HEADER} headers are not supported.")
    version = values.pop() if values else ""
    if not version or _is_version_0_3(version):
        return constants.PROTOCOL_VERSION_0_3
    if _is_version_1_0(version):
        return constants.PROTOCOL_VERSION_1_0
    raise VersionNotSupportedError(
        message=f"A2A version '{version[:64]}' is not supported. Expected version '1.0' or '0.3'."
    )


def _stream_payload(item: "Any") -> "dict[str, Any]":
    response = proto_utils.to_stream_response(item)
    if response.WhichOneof("payload") is None:
        msg = "A2A stream event has no supported payload"
        raise ValueError(msg)
    return _message_to_dict(response)


async def _sse_response(
    request: "Request[Any, Any, Any]",
    cleanup_timeout: "float",
    open_stream: "Callable[[], Any]",
    build_headers: "Callable[[], dict[str, str]]",
    serialize: "Callable[[Any], str]",
    format_error: "Callable[[Exception], str]",
    *,
    error_event: "str | None" = "error",
) -> "ServerSentEvent":
    """Stream handler events as SSE, fixing the response headers before the first event is sent."""
    headers: dict[str, str] | None = None

    async def produce(sender: "MemoryObjectSendStream[ServerSentEventMessage]") -> "None":
        nonlocal headers
        async with aclosing(open_stream()) as stream:
            async for item in stream:
                if headers is None:
                    headers = build_headers()
                await sender.send(ServerSentEventMessage(data=serialize(item)))
            if headers is None:
                headers = build_headers()

    owner = start_stream(request.scope, produce, capacity=1, cleanup_timeout=cleanup_timeout)
    try:
        first = await prefetch_stream(request.scope, request.receive, owner)
    except anyio.EndOfStream:
        first = None

    async def events() -> "AsyncGenerator[ServerSentEventMessage, None]":
        try:
            if first is not None:
                yield first
            async for item in owner.receiver:
                yield item
            await owner.result()
        except Exception as exc:
            if not isinstance(exc, A2AError):
                logger.exception("Unhandled A2A SSE stream error")
            yield ServerSentEventMessage(data=format_error(exc), event=error_event)
        finally:
            await owner.close()

    return ServerSentEvent(events(), headers=headers)


def _rest_stream_error(exc: "Exception") -> "str":
    return _sse_data(build_rest_error_payload(exc if isinstance(exc, A2AError) else RestInternalError()))


def _serves_interface(interface: "AgentInterface", path: "str") -> "bool":
    """Return whether `interface` is an absolute JSONRPC or HTTP+JSON 1.0 URL that ends with the A2A path.

    A suffix match allows the app to be served under a proxy prefix or ASGI
    ``root_path``, where the public URL is longer than the route path.
    """
    if not _is_version_1_0(interface.protocol_version) or interface.protocol_binding not in {
        constants.TransportProtocol.JSONRPC.value,
        constants.TransportProtocol.HTTP_JSON.value,
    }:
        return False
    url = urlparse(interface.url)
    url_path = url.path.rstrip("/")
    route_path = path.rstrip("/")
    path_matches = url_path == "" if route_path == "" else url_path.endswith(route_path)
    return url.scheme.lower() in {"http", "https"} and bool(url.netloc) and path_matches


def _with_v03_interfaces(card: "AgentCard", config: "A2AConfig") -> "AgentCard":
    """Return a copy of `card` that also declares A2A 0.3 at the URLs that this plugin serves."""
    prepared = AgentCard()
    prepared.CopyFrom(card)
    http_json = constants.TransportProtocol.HTTP_JSON.value
    json_rpc = constants.TransportProtocol.JSONRPC.value
    declared = False
    for interface in prepared.supported_interfaces:
        if interface.protocol_binding == "HTTP_JSON":
            interface.protocol_binding = http_json
        if interface.protocol_version in {"", constants.PROTOCOL_VERSION_0_3}:
            interface.protocol_version = _PROTOCOL_VERSION_0_3_0
        declared = declared or _is_version_0_3(interface.protocol_version)
    if declared:
        return prepared
    served = {json_rpc, http_json} if config.enable_http_json else {json_rpc}
    current = [item for item in prepared.supported_interfaces if _serves_interface(item, config.path)]
    mirrored = [(item.url, item.protocol_binding) for item in current if item.protocol_binding in served]
    prepared.supported_interfaces.extend(
        AgentInterface(url=url, protocol_binding=binding, protocol_version=_PROTOCOL_VERSION_0_3_0)
        for url, binding in mirrored or [(item.url, json_rpc) for item in current[:1]]
    )
    return prepared


def _public_card(card: "AgentCard", config: "A2AConfig") -> "dict[str, Any]":
    """Render the 1.0 card with the 0.3 fields added.

    `supportedInterfaces` keeps its original entries, so 1.0 clients read the
    same card and any card signature stays valid.
    """
    return {
        **agent_card_to_dict(_with_v03_interfaces(card, config)),
        "supportedInterfaces": _message_to_dict(card)["supportedInterfaces"],
    }


class _V03Compat:
    """Translate A2A 0.3 JSON-RPC and HTTP+JSON requests to and from the 1.0 request handler."""

    def __init__(self, rpc: "_JsonRpcTransport") -> "None":
        self._rpc = rpc
        self._handler = RequestHandler03(request_handler=rpc.handler)
        self._rest_handler = REST03Handler(request_handler=rpc.handler)

    @staticmethod
    def matches(request: "Request[Any, Any, Any]") -> "bool":
        """Return whether a tenant-prefixed REST request is an A2A 0.3 `/v1/...` call."""
        if request.path_params.get("tenant") != "v1":
            return False
        try:
            return _requested_version(request) == constants.PROTOCOL_VERSION_0_3
        except VersionNotSupportedError:
            return False

    async def handle_jsonrpc(
        self,
        request: "Request[Any, Any, Any]",
        request_id: "str | int | float | None",
        method: "str",
        raw_params: "dict[str, Any]",
    ) -> "Response[Any]":
        """Run a 0.3 JSON-RPC method, passing its 1.0 name to the context builder."""
        context: ServerCallContext | None = None
        core_method, request_type, handler_name = _V03_JSONRPC_METHODS[method]
        core_params: Any = None
        try:
            try:
                call: Any = request_type.model_validate(
                    {"jsonrpc": "2.0", "id": request_id, "method": method, "params": raw_params}
                )
                if core_method in _SEND_METHODS:
                    call = types_v03.SendMessageRequest(id=call.id, params=call.params)
                    core_params = conversions.to_core_send_message_request(call)
                elif core_method == "SubscribeToTask":
                    core_params = conversions.to_core_subscribe_to_task_request(call)
                elif core_method == "GetTask":
                    core_params = conversions.to_core_get_task_request(call)
            except (KeyError, ParseError, ValueError) as exc:
                return self._rpc.response(request, self._error(request_id, InvalidParamsError(data=str(exc))), None)
            context = await self._rpc.build_context(request, core_params, core_method, request_id)
            if core_method in _STREAMING_METHODS:
                active_context = context
                return await _sse_response(
                    request,
                    self._rpc.config.stream_cleanup_timeout,
                    lambda: self._rpc.open_stream(core_method, core_params, active_context),
                    lambda: self._rpc.extension_headers(request, active_context),
                    lambda item: self._stream_event(item, call.id).model_dump_json(by_alias=True, exclude_none=True),
                    lambda exc: _sse_data(self._error(request_id, exc)),
                    error_event=None,
                )
            if core_method == "GetExtendedAgentCard":
                result: Any = await self._extended_card(context)
            else:
                result = await getattr(self._handler, handler_name)(call, context)
            return self._rpc.response(request, _success_response(request_id, _dump_v03(result)), context)
        except A2AError as exc:
            return self._rpc.response(request, self._error(request_id, exc), context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A 0.3 JSON-RPC error")
            return self._rpc.response(request, self._error(request_id, InternalError()), context)

    async def handle_rest(
        self,
        request: "Request[Any, Any, Any]",
        rest: "_HttpJsonTransport",
        method: "str",
        task_id: "str" = "",
    ) -> "Response[Any]":
        """Run a 0.3 HTTP+JSON operation identified by its 1.0 name."""
        context: ServerCallContext | None = None
        try:
            body = await request.body()
            params: Any = None
            if method in _SEND_METHODS:
                params = self._parse_send(body)
            elif method == "SubscribeToTask":
                params = SubscribeToTaskRequest(id=task_id)
            elif method == "GetTask":
                self._check_history_length(request)
            context = await self._rpc.build_context(request, params, method, None, use_path_tenant=False)
            if method in _STREAMING_METHODS:
                active_context = context
                return await _sse_response(
                    request,
                    self._rpc.config.stream_cleanup_timeout,
                    lambda: self._rpc.open_stream(method, params, active_context),
                    lambda: self._rpc.extension_headers(request, active_context),
                    lambda item: _sse_data(
                        _message_to_dict(v03_proto_utils.ToProto.stream_response(self._stream_event(item, "").result))
                    ),
                    _rest_stream_error,
                )
            if method == "GetExtendedAgentCard":
                payload = _dump_v03(await self._extended_card(context))
            else:
                proxy = SimpleNamespace(
                    path_params={**request.path_params, "id": task_id},
                    query_params=request.query_params,
                    body=request.body,
                )
                payload = await getattr(self._rest_handler, _V03_REST_METHODS[method])(proxy, context)
            return rest.json_response(request, payload, context, media_type=MediaType.JSON)
        except (A2AError, ParseError) as exc:
            return rest.error_response(request, exc, context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A 0.3 HTTP+JSON error")
            return rest.error_response(request, RestInternalError(), context)

    @staticmethod
    def _stream_event(item: "Any", request_id: "str | int | None") -> "Any":
        return conversions.to_compat_stream_response(proto_utils.to_stream_response(item), request_id)

    @staticmethod
    def _check_history_length(request: "Request[Any, Any, Any]") -> "None":
        """Reject a `historyLength` that the 1.0 request type cannot hold."""
        try:
            GetTaskRequest(history_length=int(request.query_params.get("historyLength") or 0))
        except ValueError as exc:
            raise A2AInvalidParamsError(message=f"Invalid historyLength: {exc}") from exc

    @staticmethod
    def _parse_send(body: "bytes") -> "SendMessageRequest":
        message = a2a_v0_3_pb2.SendMessageRequest()
        proto_utils.parse_lenient(body, message)
        if not message.HasField("request"):
            raise A2AInvalidParamsError(message="SendMessageRequest requires a 'message' field")
        try:
            params = v03_proto_utils.FromProto.message_send_params(message)
            return conversions.to_core_send_message_request(types_v03.SendMessageRequest(id="", params=params))
        except (KeyError, ValueError) as exc:
            raise A2AInvalidParamsError(message=str(exc)) from exc

    async def _extended_card(self, context: "ServerCallContext") -> "Any":
        card = await self._rpc.handler.on_get_extended_agent_card(GetExtendedAgentCardRequest(), context)
        return conversions.to_compat_agent_card(_with_v03_interfaces(card, self._rpc.config))

    def _error(
        self,
        request_id: "str | int | float | None",
        error: "Exception | JSONRPCError | A2AError",
    ) -> "dict[str, Any]":
        if not isinstance(error, A2AError):
            return self._rpc.error_payload(request_id, error)
        code = JSON_RPC_ERROR_CODE_MAP.get(type(error), _INTERNAL_ERROR_CODE)
        detail = types_v03.JSONRPCError(
            code=code if code in _V03_ERROR_CODES else _INTERNAL_ERROR_CODE,
            message=error.message,
            data=error.data,
        )
        return {"jsonrpc": "2.0", "id": request_id, "error": _dump_v03(detail)}


def _dump_v03(value: "Any") -> "Any":
    if isinstance(value, list):
        return [_dump_v03(item) for item in value]
    return None if value is None else value.model_dump(mode="json", by_alias=True, exclude_none=True)


def _validate_card(card: "AgentCard", path: "str") -> "None":
    """Require at least one interface that this plugin serves."""
    for interface in card.supported_interfaces:
        if interface.protocol_binding == "HTTP_JSON":
            interface.protocol_binding = constants.TransportProtocol.HTTP_JSON.value
    if not any(_serves_interface(interface, path) for interface in card.supported_interfaces):
        msg = (
            "AgentCard must advertise an absolute JSONRPC or HTTP+JSON supported interface "
            "for protocol 1.0 matching the A2A path"
        )
        raise ValueError(msg)


class _LitestarQueryParams:
    """Adapter exposing Starlette-compatible ``getlist`` over Litestar ``query_params``."""

    def __init__(self, query_params: "Any") -> "None":
        self._query_params = query_params

    def keys(self) -> "Any":
        return self._query_params.keys()

    def getlist(self, key: "str") -> "list[Any]":
        return list(self._query_params.get_all(key, default=[]))


def _etag_matches(if_none_match: "str", etag: "str") -> "bool":
    """Apply RFC 9110 weak comparison of ``If-None-Match`` against ``etag``."""
    candidates = [candidate.strip() for candidate in if_none_match.split(",")]
    return "*" in candidates or etag in (candidate.removeprefix("W/") for candidate in candidates)


class _JsonRpcTransport:
    _models: "dict[str, type[Any]]" = {
        "SendMessage": SendMessageRequest,
        "SendStreamingMessage": SendMessageRequest,
        "GetTask": GetTaskRequest,
        "ListTasks": ListTasksRequest,
        "CancelTask": CancelTaskRequest,
        "CreateTaskPushNotificationConfig": TaskPushNotificationConfig,
        "GetTaskPushNotificationConfig": GetTaskPushNotificationConfigRequest,
        "ListTaskPushNotificationConfigs": ListTaskPushNotificationConfigsRequest,
        "DeleteTaskPushNotificationConfig": DeleteTaskPushNotificationConfigRequest,
        "SubscribeToTask": SubscribeToTaskRequest,
        "GetExtendedAgentCard": GetExtendedAgentCardRequest,
    }

    def __init__(
        self,
        handler: "RequestHandler",
        config: "A2AConfig",
        agent_card: "AgentCard",
    ) -> "None":
        self.handler = handler
        self.config = config
        self.agent_card = agent_card
        self._advertised_extensions: frozenset[str] = frozenset(
            extension.uri for extension in agent_card.capabilities.extensions
        )
        self._required_extensions: frozenset[str] = frozenset(
            extension.uri for extension in agent_card.capabilities.extensions if extension.required
        )
        self.v03 = _V03Compat(self)

    @staticmethod
    def _resolve_tenant(
        request: "Request[Any, Any, Any]",
        explicit_tenant: "str" = "",
        *,
        tenant_header: "str | None" = "X-A2A-Tenant",
        use_path_tenant: "bool" = True,
    ) -> "str":
        """Resolve A2A tenant from URL path parameter, explicit parameter, or request header.

        Raises ``InvalidParamsError`` when both the URL path ``{tenant}`` and an
        explicit ``params.tenant`` are supplied with different values.
        """
        path_tenant = ""
        path_params = getattr(request, "path_params", None)
        if use_path_tenant and isinstance(path_params, Mapping):
            raw_path_tenant = path_params.get("tenant")
            if isinstance(raw_path_tenant, str) and raw_path_tenant:
                path_tenant = raw_path_tenant
        if path_tenant:
            if explicit_tenant and explicit_tenant != path_tenant:
                msg = "Request tenant parameter does not match URL path tenant"
                raise A2AInvalidParamsError(message=msg)
            return path_tenant
        if explicit_tenant:
            return explicit_tenant
        if tenant_header:
            header_tenant = request.headers.get(tenant_header, "").strip()
            if header_tenant:
                return header_tenant
        return ""

    def extension_headers(
        self,
        request: "Request[Any, Any, Any]",
        context: "ServerCallContext",
    ) -> "dict[str, str]":
        activated = context.state.get("a2a_activated_extensions", set())
        if not isinstance(activated, set) or any(not isinstance(uri, str) for uri in activated):
            msg = "Activated extensions must be a set of URI strings"
            raise ValueError(msg)
        if any(not uri or any(char == "," or not "!" <= char <= "~" for char in uri) for uri in activated):
            msg = "Activated extension URI is not safe for a response header"
            raise ValueError(msg)
        requested = _requested_extensions_for_request(request)
        if not activated <= requested & self._advertised_extensions:
            msg = "Activated extensions must be requested and advertised"
            raise ValueError(msg)
        if not activated:
            return {}
        joined = ", ".join(sorted(activated))
        if _requested_version(request) == constants.PROTOCOL_VERSION_0_3:
            return {HTTP_EXTENSION_HEADER: joined, X_A2A_EXTENSION_HEADER: joined}
        return {HTTP_EXTENSION_HEADER: joined}

    async def build_context(
        self,
        request: "Request[Any, Any, Any]",
        params: "Any",
        method: "str",
        request_id: "str | int | float | None",
        *,
        use_path_tenant: "bool" = True,
    ) -> "ServerCallContext":
        context = _default_context_builder(request)
        context.tenant = self._resolve_tenant(
            request,
            getattr(params, "tenant", ""),
            tenant_header=self.config.tenant_header,
            use_path_tenant=use_path_tenant,
        )
        context.state["method"] = method
        context.state["request_id"] = request_id
        requested = set(context.requested_extensions)
        if not self._required_extensions <= requested:
            raise ExtensionSupportRequiredError
        if isinstance(params, SendMessageRequest) and params.HasField("message"):
            try:
                validate_message_file_uris(params.message, policy=self.config.file_uri_policy)
            except FileUriPolicyError as exc:
                raise A2AInvalidParamsError(message=str(exc)) from exc
            a2ui_caps = extract_a2a_a2ui_capabilities(params.message)
            if a2ui_caps is not None:
                context.state["a2ui_renderer_capabilities"] = a2ui_caps
            a2ui_data_model = extract_a2a_a2ui_data_model(params.message)
            if a2ui_data_model is not None:
                context.state["a2ui_renderer_data_model"] = a2ui_data_model
        if (
            self.config.a2ui_config is not None
            and A2UI_A2A_EXTENSION in self._advertised_extensions
            and A2UI_A2A_EXTENSION in requested
        ):
            activated = context.state.setdefault("a2a_activated_extensions", set())
            if isinstance(activated, set):
                activated.add(A2UI_A2A_EXTENSION)
        if self.config.context_builder is not None:
            result = self.config.context_builder(request, context)
            context = await result if isawaitable(result) else result
        user = context.user
        if isinstance(user, _LitestarUser) and user.is_authenticated and not user.user_name:
            msg = (
                "The authenticated principal has no id, sub or username, so it would share the anonymous "
                "task owner. Set context.user in an A2AConfig.context_builder."
            )
            raise RuntimeError(msg)
        self.extension_headers(request, context)
        return context

    def response(
        self,
        request: "Request[Any, Any, Any]",
        payload: "dict[str, Any]",
        context: "ServerCallContext | None",
    ) -> "Response[Any]":
        """Build a JSON-RPC HTTP response preserving valid activated extension headers."""
        try:
            headers = self.extension_headers(request, context) if context is not None else {}
        except ValueError:
            logger.exception("Invalid A2A extension activation")
            payload = self.error_payload(payload["id"], InternalError())
            headers = {}
        return Response(content=payload, media_type=MediaType.JSON, headers=headers)

    @staticmethod
    def error_payload(
        request_id: "str | int | float | None", error: "Exception | JSONRPCError | A2AError"
    ) -> "dict[str, Any]":
        """Build an A2A 1.0 JSON-RPC error envelope, hiding details of unexpected exceptions."""
        if not isinstance(error, A2AError | JSONRPCError):
            error = InternalError()
        response = build_error_response(None, error)
        response["id"] = request_id
        return response

    @staticmethod
    def validate_version(request: "Request[Any, Any, Any]", expected: "str" = constants.PROTOCOL_VERSION_1_0) -> "None":
        """Raise `VersionNotSupportedError` unless the request asks for the `expected` A2A version."""
        if _requested_version(request) != expected:
            raise VersionNotSupportedError(
                message=f"The {constants.VERSION_HEADER} header is required to be '{expected}' for this operation."
            )

    async def _read_envelope(  # noqa: PLR0911
        self, request: "Request[Any, Any, Any]"
    ) -> "tuple[Any, str, dict[str, Any]] | dict[str, Any]":
        """Validate the JSON-RPC envelope.

        Returns:
            ``(id, method, params)``, where ``id`` is ``_MISSING_ID`` for a
            notification, or the JSON-RPC error response to send instead.
        """
        if not await request.body():
            return self.error_payload(None, JSONParseError(message="Request body is empty"))
        try:
            body = await request.json()
        except (ValueError, SerializationException) as exc:
            return self.error_payload(None, JSONParseError(message=str(exc)))
        if not isinstance(body, dict):
            return self.error_payload(None, InvalidRequestError())
        candidate_id = body.get("id", _MISSING_ID)
        request_id = None
        if candidate_id is not _MISSING_ID:
            if isinstance(candidate_id, bool) or not isinstance(candidate_id, str | int | float | type(None)):
                return self.error_payload(None, InvalidRequestError(message="Invalid request ID"))
            if isinstance(candidate_id, float) and not math.isfinite(candidate_id):
                return self.error_payload(None, InvalidRequestError(message="Invalid request ID"))
            request_id = candidate_id
        if body.get("jsonrpc") != "2.0":
            return self.error_payload(
                request_id, InvalidRequestError(message="Invalid request: 'jsonrpc' must be exactly '2.0'")
            )
        method = body.get("method")
        if not isinstance(method, str) or not method:
            return self.error_payload(request_id, InvalidRequestError(message="Method is required"))
        raw_params = body.get("params", {})
        if isinstance(raw_params, list):
            return self.error_payload(request_id, InvalidParamsError(message="Parameters must be an object"))
        if not isinstance(raw_params, dict):
            return self.error_payload(request_id, InvalidRequestError(message="Parameters must be an object"))
        return candidate_id, method, raw_params

    async def handle(self, request: "Request[Any, Any, Any]") -> "dict[str, Any] | Response[Any]":  # noqa: PLR0911
        request_id: str | int | float | None = None
        context: ServerCallContext | None = None
        try:
            envelope = await self._read_envelope(request)
            if isinstance(envelope, dict):
                return envelope
            candidate_id, method, raw_params = envelope
            if candidate_id is _MISSING_ID:
                return Response(content=None, status_code=HTTP_204_NO_CONTENT)
            request_id = candidate_id
            if method in _V03_JSONRPC_METHODS:
                self.validate_version(request, constants.PROTOCOL_VERSION_0_3)
                return await self.v03.handle_jsonrpc(request, request_id, method, raw_params)
            model = self._models.get(method)
            if model is None:
                _requested_version(request)
                return self.error_payload(request_id, MethodNotFoundError())
            self.validate_version(request)
            try:
                params = ParseDict(raw_params, model())
            except Exception as exc:  # noqa: BLE001
                return self.error_payload(request_id, InvalidParamsError(data=str(exc)))

            context = await self.build_context(request, params, method, request_id)
            if method in ("SendStreamingMessage", "SubscribeToTask"):
                return await self._stream(request, method, params, context, request_id)
            result = await self.dispatch(method, params, context)
            return self.response(request, _success_response(request_id, result), context)
        except A2AError as exc:
            return self.response(request, self.error_payload(request_id, exc), context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A JSON-RPC error")
            return self.response(request, self.error_payload(request_id, InternalError()), context)

    async def dispatch(  # noqa: PLR0911
        self, method: "str", params: "Any", context: "ServerCallContext"
    ) -> "dict[str, Any] | None":
        result: Any
        if method == "SendMessage":
            result = await self.handler.on_message_send(params, context)
            response = (
                SendMessageResponse(task=result) if isinstance(result, Task) else SendMessageResponse(message=result)
            )
            return _message_to_dict(response)
        if method == "GetTask":
            result = await self.handler.on_get_task(params, context)
            if result is None:
                raise TaskNotFoundError
            return _message_to_dict(result)
        if method == "ListTasks":
            listed = _message_to_dict(
                await self.handler.on_list_tasks(params, context), always_print_fields_with_no_presence=True
            )
            if not params.include_artifacts:
                for task in listed.get("tasks", []):
                    task.pop("artifacts", None)
            return listed
        if method == "CancelTask":
            result = await self.handler.on_cancel_task(params, context)
            if result is None:
                raise TaskNotFoundError
            return _message_to_dict(result)
        if method == "CreateTaskPushNotificationConfig":
            return _message_to_dict(await self.handler.on_create_task_push_notification_config(params, context))
        if method == "GetTaskPushNotificationConfig":
            return _message_to_dict(await self.handler.on_get_task_push_notification_config(params, context))
        if method == "ListTaskPushNotificationConfigs":
            return _message_to_dict(await self.handler.on_list_task_push_notification_configs(params, context))
        if method == "DeleteTaskPushNotificationConfig":
            await self.handler.on_delete_task_push_notification_config(params, context)
            return None
        if method == "GetExtendedAgentCard":
            return _message_to_dict(await self.handler.on_get_extended_agent_card(params, context))
        raise UnsupportedOperationError(message=f"Method {method} is not supported.")

    async def _stream(
        self,
        request: "Request[Any, Any, Any]",
        method: "str",
        params: "Any",
        context: "ServerCallContext",
        request_id: "str | int | float | None",
    ) -> "ServerSentEvent":
        return await _sse_response(
            request,
            self.config.stream_cleanup_timeout,
            lambda: self.open_stream(method, params, context),
            lambda: self.extension_headers(request, context),
            lambda item: _sse_data(_success_response(request_id, _stream_payload(item))),
            lambda exc: _sse_data(self.error_payload(request_id, exc)),
        )

    def open_stream(self, method: "str", params: "Any", context: "ServerCallContext") -> "Any":
        """Open the request handler's event stream for a streaming A2A 1.0 operation."""
        if method == "SendStreamingMessage":
            return self.handler.on_message_send_stream(params, context)
        return self.handler.on_subscribe_to_task(params, context)


class _HttpJsonTransport:
    """Native Litestar HTTP+JSON REST transport, passing `/v1/...` requests for A2A 0.3 to `_V03Compat`."""

    def __init__(self, rpc_transport: "_JsonRpcTransport") -> "None":
        self._rpc = rpc_transport
        self.config = rpc_transport.config

    @staticmethod
    def _query_params(request: "Request[Any, Any, Any]") -> "Any":
        return _LitestarQueryParams(request.query_params)

    def json_response(
        self,
        request: "Request[Any, Any, Any]",
        payload: "dict[str, Any]",
        context: "ServerCallContext | None",
        *,
        media_type: "str" = constants.A2A_JSON_MEDIA_TYPE,
    ) -> "Response[Any]":
        """Build an HTTP+JSON response preserving valid activated extension headers."""
        try:
            headers = self._rpc.extension_headers(request, context) if context is not None else {}
        except ValueError:
            logger.exception("Invalid A2A extension activation")
            return self.error_response(request, RestInternalError(), None)
        return Response(content=payload, media_type=media_type, headers=headers)

    def error_response(
        self,
        request: "Request[Any, Any, Any]",
        error: "Any",
        context: "ServerCallContext | None",
    ) -> "Response[Any]":
        """Build a JSON HTTP error response preserving any valid activated extension headers."""
        headers: dict[str, str] = {}
        if context is not None:
            try:
                headers = self._rpc.extension_headers(request, context)
            except ValueError:
                headers = {}
        payload = build_rest_error_payload(error)
        status_code = int(payload.get("error", {}).get("code", 500))
        return Response(content=payload, status_code=status_code, media_type=MediaType.JSON, headers=headers)

    async def _run_unary(
        self,
        request: "Request[Any, Any, Any]",
        method: "str",
        params: "Any",
        *,
        version_validated: "bool" = False,
    ) -> "Response[Any]":
        context: ServerCallContext | None = None
        try:
            if not version_validated:
                self._rpc.validate_version(request)
            context = await self._rpc.build_context(request, params, method, None)
            result = await self._rpc.dispatch(method, params, context)
            return self.json_response(request, result or {}, context)
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A HTTP+JSON error")
            return self.error_response(request, RestInternalError(), context)

    async def _stream(
        self,
        request: "Request[Any, Any, Any]",
        method: "str",
        params: "Any",
        context: "ServerCallContext",
    ) -> "ServerSentEvent":
        return await _sse_response(
            request,
            self.config.stream_cleanup_timeout,
            lambda: self._rpc.open_stream(method, params, context),
            lambda: self._rpc.extension_headers(request, context),
            lambda item: _sse_data(_stream_payload(item)),
            _rest_stream_error,
        )

    async def send_message(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "SendMessage")
        try:
            self._rpc.validate_version(request)
            params = SendMessageRequest()
            raw_body = await request.body()
            if raw_body:
                proto_utils.parse_lenient(raw_body, params)
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, None)
        return await self._run_unary(request, "SendMessage", params, version_validated=True)

    async def send_message_stream(self, request: "Request[Any, Any, Any]") -> "Response[Any] | ServerSentEvent":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "SendStreamingMessage")
        context: ServerCallContext | None = None
        try:
            self._rpc.validate_version(request)
            params = SendMessageRequest()
            raw_body = await request.body()
            if raw_body:
                proto_utils.parse_lenient(raw_body, params)
            context = await self._rpc.build_context(request, params, "SendStreamingMessage", None)
            return await self._stream(request, "SendStreamingMessage", params, context)
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A HTTP+JSON stream setup error")
            return self.error_response(request, RestInternalError(), context)

    async def _handle_task_get(
        self,
        request: "Request[Any, Any, Any]",
        task_segment: "str",
    ) -> "Response[Any] | ServerSentEvent":
        context: ServerCallContext | None = None
        try:
            self._rpc.validate_version(request)
            if task_segment.endswith(":subscribe"):
                sub_params = SubscribeToTaskRequest(id=task_segment.removesuffix(":subscribe"))
                context = await self._rpc.build_context(request, sub_params, "SubscribeToTask", None)
                return await self._stream(request, "SubscribeToTask", sub_params, context)
            get_params = GetTaskRequest()
            proto_utils.parse_params(self._query_params(request), get_params)
            get_params.id = task_segment
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A HTTP+JSON task route error")
            return self.error_response(request, RestInternalError(), context)
        return await self._run_unary(request, "GetTask", get_params, version_validated=True)

    async def _handle_v03_task_segment(self, request: "Request[Any, Any, Any]", task_segment: "str") -> "Response[Any]":
        task_id, _, action = task_segment.rpartition(":")
        if action == "subscribe":
            return await self._rpc.v03.handle_rest(request, self, "SubscribeToTask", task_id)
        if request.method == "GET":
            return await self._rpc.v03.handle_rest(request, self, "GetTask", task_segment)
        if action == "cancel":
            return await self._rpc.v03.handle_rest(request, self, "CancelTask", task_id)
        return Response(content={"detail": "Not Found"}, status_code=HTTP_404_NOT_FOUND, media_type=MediaType.JSON)

    async def handle_task_segment(  # noqa: PLR0911
        self,
        request: "Request[Any, Any, Any]",
        task_segment: "str",
    ) -> "Response[Any] | ServerSentEvent":
        if self._rpc.v03.matches(request):
            return await self._handle_v03_task_segment(request, task_segment)
        context: ServerCallContext | None = None
        try:
            if request.method == "GET":
                return await self._handle_task_get(request, task_segment)

            if task_segment.endswith(":cancel"):
                self._rpc.validate_version(request)
                cancel_params = CancelTaskRequest()
                raw_body = await request.body()
                if raw_body:
                    proto_utils.parse_lenient(raw_body, cancel_params)
                cancel_params.id = task_segment.removesuffix(":cancel")
                return await self._run_unary(request, "CancelTask", cancel_params, version_validated=True)

            if task_segment.endswith(":subscribe"):
                self._rpc.validate_version(request)
                post_sub_params = SubscribeToTaskRequest()
                raw_body = await request.body()
                if raw_body:
                    proto_utils.parse_lenient(raw_body, post_sub_params)
                post_sub_params.id = task_segment.removesuffix(":subscribe")
                context = await self._rpc.build_context(request, post_sub_params, "SubscribeToTask", None)
                return await self._stream(request, "SubscribeToTask", post_sub_params, context)

            return Response(content={"detail": "Not Found"}, status_code=HTTP_404_NOT_FOUND, media_type=MediaType.JSON)
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, context)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unhandled A2A HTTP+JSON task route error")
            return self.error_response(request, RestInternalError(), context)

    async def list_tasks(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
        try:
            self._rpc.validate_version(request)
            params = ListTasksRequest()
            proto_utils.parse_params(self._query_params(request), params)
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, None)
        return await self._run_unary(request, "ListTasks", params, version_validated=True)

    async def create_push_config(self, request: "Request[Any, Any, Any]", task_id: "str") -> "Response[Any]":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "CreateTaskPushNotificationConfig", task_id)
        try:
            self._rpc.validate_version(request)
            params = TaskPushNotificationConfig()
            raw_body = await request.body()
            if raw_body:
                proto_utils.parse_lenient(raw_body, params)
            params.task_id = task_id
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, None)
        return await self._run_unary(request, "CreateTaskPushNotificationConfig", params, version_validated=True)

    async def list_push_configs(self, request: "Request[Any, Any, Any]", task_id: "str") -> "Response[Any]":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "ListTaskPushNotificationConfigs", task_id)
        try:
            self._rpc.validate_version(request)
            params = ListTaskPushNotificationConfigsRequest()
            proto_utils.parse_params(self._query_params(request), params)
            params.task_id = task_id
        except (A2AError, ParseError) as exc:
            return self.error_response(request, exc, None)
        return await self._run_unary(request, "ListTaskPushNotificationConfigs", params, version_validated=True)

    async def get_push_config(
        self,
        request: "Request[Any, Any, Any]",
        task_id: "str",
        push_id: "str",
    ) -> "Response[Any]":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "GetTaskPushNotificationConfig", task_id)
        params = GetTaskPushNotificationConfigRequest(task_id=task_id, id=push_id)
        return await self._run_unary(request, "GetTaskPushNotificationConfig", params)

    async def delete_push_config(
        self,
        request: "Request[Any, Any, Any]",
        task_id: "str",
        push_id: "str",
    ) -> "Response[Any]":
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "DeleteTaskPushNotificationConfig", task_id)
        params = DeleteTaskPushNotificationConfigRequest(task_id=task_id, id=push_id)
        return await self._run_unary(request, "DeleteTaskPushNotificationConfig", params)

    async def extended_agent_card(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
        params = GetExtendedAgentCardRequest()
        return await self._run_unary(request, "GetExtendedAgentCard", params)

    async def v03_extended_agent_card(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
        """Serve the A2A 0.3 `GET /v1/card` route, which has no 1.0 counterpart at the same path."""
        if self._rpc.v03.matches(request):
            return await self._rpc.v03.handle_rest(request, self, "GetExtendedAgentCard")
        return Response(content={"detail": "Not Found"}, status_code=HTTP_404_NOT_FOUND, media_type=MediaType.JSON)


class BoundedInMemoryTaskStore(TaskStore):
    """Owner-scoped in-memory A2A TaskStore enforcing per-owner LRU capacity and TTL expiration."""

    def __init__(
        self,
        *,
        owner_resolver: "OwnerResolver | None" = None,
        max_tasks: "int" = 1024,
        ttl_seconds: "float" = 3600.0,
        use_copying: "bool" = True,
    ) -> "None":
        """Initialize the bounded in-memory task store.

        Args:
            owner_resolver: Optional callback deriving the task owner key from `ServerCallContext`.
            max_tasks: Maximum number of tasks retained per owner before evicting the oldest task.
            ttl_seconds: Time-to-live in seconds before retained tasks expire.
            use_copying: Whether the underlying `InMemoryTaskStore` deep-copies saved and returned tasks.
        """
        if isinstance(max_tasks, bool) or max_tasks <= 0:
            msg = "max_tasks must be a positive integer"
            raise ValueError(msg)
        if isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            msg = "ttl_seconds must be positive and finite"
            raise ValueError(msg)
        effective_resolver = owner_resolver if owner_resolver is not None else resolve_user_scope
        self._owner_resolver: OwnerResolver = effective_resolver
        self._max_tasks = max_tasks
        self._ttl_seconds = float(ttl_seconds)
        self._store = InMemoryTaskStore(owner_resolver=effective_resolver, use_copying=use_copying)
        self._lock = anyio.Lock()
        self._expiry_by_owner: dict[str, OrderedDict[str, float]] = {}

    async def _purge_expired(self, owner: "str", context: "ServerCallContext", now: "float") -> "None":
        owner_tasks = self._expiry_by_owner.get(owner)
        if not owner_tasks:
            return
        expired_ids = [task_id for task_id, expires_at in owner_tasks.items() if expires_at <= now]
        for task_id in expired_ids:
            del owner_tasks[task_id]
            await self._store.delete(task_id, context)
        if not owner_tasks:
            self._expiry_by_owner.pop(owner, None)

    async def save(self, task: "Task", context: "ServerCallContext") -> "None":
        """Persist or update a task, purging expired entries and evicting oldest per-owner LRU entries."""
        async with self._lock:
            owner = self._owner_resolver(context)
            now = time.monotonic()
            await self._purge_expired(owner, context, now)
            owner_tasks = self._expiry_by_owner.setdefault(owner, OrderedDict())
            existed = task.id in owner_tasks
            owner_tasks[task.id] = now + self._ttl_seconds
            if existed:
                owner_tasks.move_to_end(task.id)
            await self._store.save(task, context)
            while len(owner_tasks) > self._max_tasks:
                evicted_id, _ = owner_tasks.popitem(last=False)
                await self._store.delete(evicted_id, context)

    async def get(self, task_id: "str", context: "ServerCallContext") -> "Task | None":
        """Retrieve a non-expired task by ID for the resolved owner."""
        async with self._lock:
            owner = self._owner_resolver(context)
            await self._purge_expired(owner, context, time.monotonic())
            return await self._store.get(task_id, context)

    async def list(self, params: "ListTasksRequest", context: "ServerCallContext") -> "ListTasksResponse":
        """List non-expired tasks matching `params` for the resolved owner."""
        async with self._lock:
            owner = self._owner_resolver(context)
            await self._purge_expired(owner, context, time.monotonic())
            return await self._store.list(params, context)

    async def delete(self, task_id: "str", context: "ServerCallContext") -> "None":
        """Delete a task by ID from both the underlying store and per-owner tracking."""
        async with self._lock:
            owner = self._owner_resolver(context)
            await self._store.delete(task_id, context)
            owner_tasks = self._expiry_by_owner.get(owner)
            if owner_tasks is not None:
                owner_tasks.pop(task_id, None)
                if not owner_tasks:
                    self._expiry_by_owner.pop(owner, None)


class LitestarA2A(InitPlugin):
    """Serve A2A 1.0 and 0.3 clients from one request handler on Litestar-native routes.

    This request-only adapter declines JSON-RPC notifications without executing
    them and returns HTTP 204. Explicit null request IDs still receive responses.
    """

    agent_card: "AgentCard"
    """Public A2A 1.0 `AgentCard` served at the discovery endpoint."""
    request_handler: "RequestHandler"
    """Resolved A2A `RequestHandler` dispatching JSON-RPC and HTTP+JSON operations."""
    config: A2AConfig
    """Active `A2AConfig` governing route paths, guards, and protocol bindings."""

    def __init__(
        self,
        agent_card: "AgentCard",
        request_handler: "RequestHandler | AgentExecutor",
        config: "A2AConfig | None" = None,
    ) -> "None":
        """Initialize the plugin.

        Args:
            agent_card: Agent card advertised at the well-known card route.
            request_handler: An A2A ``RequestHandler``, or an ``AgentExecutor`` that is
                wrapped in ``DefaultRequestHandler`` with a ``BoundedInMemoryTaskStore``.
            config: Route and protocol configuration. Defaults to ``A2AConfig()``.
        """
        self.config = config or A2AConfig()
        effective_card = (
            attach_a2ui_extension(agent_card, self.config.a2ui_config)
            if self.config.a2ui_config is not None
            else agent_card
        )
        self.agent_card = effective_card
        self.request_handler: RequestHandler = (
            DefaultRequestHandler(
                agent_executor=request_handler,
                task_store=BoundedInMemoryTaskStore(
                    max_tasks=self.config.max_tasks,
                    ttl_seconds=self.config.task_ttl_seconds,
                ),
                agent_card=effective_card,
                plugins=build_a2a_plugins(self.config.telemetry),
            )
            if isinstance(request_handler, AgentExecutor)
            else request_handler
        )
        if (
            self.config.telemetry is not None
            and self.config.telemetry.enable_spans
            and self.request_handler is request_handler
            and not traces_a2a_requests(getattr(request_handler, "plugins", None))
        ):
            logger.warning(
                "A2AConfig.telemetry does not apply to a request handler that you create. "
                "Pass plugins=build_a2a_plugins(telemetry) to the handler instead."
            )
        _validate_card(effective_card, self.config.path)

    def _route_opt_with_asyncapi(
        self,
        base_opt: "dict[str, Any]",
        kind: "A2AAsyncAPIKind",
    ) -> "dict[str, Any]":
        opt = dict(base_opt)
        if self.config.include_in_schema and _typing.ASYNCAPI_OPT_KEY not in opt:
            metadata = build_a2a_sse_metadata(kind)
            if metadata is not None:
                opt.setdefault(_typing.ASYNCAPI_OPT_KEY, metadata)
        return opt

    def _build_http_json_handlers(
        self,
        rest_transport: "_HttpJsonTransport",
        base_prefix: "str",
        route_opt: "dict[str, Any]",
    ) -> "list[Any]":
        def _paths(suffix: "str") -> "list[str]":
            return [f"{base_prefix}{suffix}", f"{base_prefix}/{{tenant:str}}{suffix}"]

        common_kwargs: dict[str, Any] = {
            "guards": self.config.guards,
            "opt": route_opt,
            "include_in_schema": self.config.include_in_schema,
        }
        stream_kwargs: dict[str, Any] = {
            **common_kwargs,
            "opt": self._route_opt_with_asyncapi(route_opt, "message_stream"),
        }
        task_segment_kwargs: dict[str, Any] = {
            **common_kwargs,
            "opt": self._route_opt_with_asyncapi(route_opt, "task_subscribe"),
        }

        @post(_paths("/message:send"), status_code=200, **common_kwargs)
        async def a2a_rest_message_send(
            request: "Request[Any, Any, Any]",
        ) -> "Response[Any]":
            return await rest_transport.send_message(request)

        @post(
            _paths("/message:stream"),
            status_code=200,
            middleware=[StreamCleanupMiddleware()],
            **stream_kwargs,
        )
        async def a2a_rest_message_stream(
            request: "Request[Any, Any, Any]",
        ) -> "ServerSentEvent":
            return cast("ServerSentEvent", await rest_transport.send_message_stream(request))

        @route(
            _paths("/tasks/{task_segment:str}"),
            http_method=["GET", "POST"],
            status_code=200,
            middleware=[StreamCleanupMiddleware()],
            **task_segment_kwargs,
        )
        async def a2a_rest_task_segment(
            request: "Request[Any, Any, Any]",
            task_segment: "FromPath[str]",
        ) -> "ServerSentEvent":
            return cast("ServerSentEvent", await rest_transport.handle_task_segment(request, task_segment))

        @get(_paths("/tasks"), **common_kwargs)
        async def a2a_rest_list_tasks(
            request: "Request[Any, Any, Any]",
        ) -> "Response[Any]":
            return await rest_transport.list_tasks(request)

        @post(_paths("/tasks/{id:str}/pushNotificationConfigs"), status_code=200, **common_kwargs)
        async def a2a_rest_create_push_config(
            request: "Request[Any, Any, Any]",
            id: "FromPath[str]",  # noqa: A002
        ) -> "Response[Any]":
            return await rest_transport.create_push_config(request, id)

        @get(_paths("/tasks/{id:str}/pushNotificationConfigs"), **common_kwargs)
        async def a2a_rest_list_push_configs(
            request: "Request[Any, Any, Any]",
            id: "FromPath[str]",  # noqa: A002
        ) -> "Response[Any]":
            return await rest_transport.list_push_configs(request, id)

        @get(_paths("/tasks/{id:str}/pushNotificationConfigs/{push_id:str}"), **common_kwargs)
        async def a2a_rest_get_push_config(
            request: "Request[Any, Any, Any]",
            id: "FromPath[str]",  # noqa: A002
            push_id: "FromPath[str]",
        ) -> "Response[Any]":
            return await rest_transport.get_push_config(request, id, push_id)

        @delete(
            _paths("/tasks/{id:str}/pushNotificationConfigs/{push_id:str}"),
            status_code=200,
            **common_kwargs,
        )
        async def a2a_rest_delete_push_config(
            request: "Request[Any, Any, Any]",
            id: "FromPath[str]",  # noqa: A002
            push_id: "FromPath[str]",
        ) -> "Response[Any]":
            return await rest_transport.delete_push_config(request, id, push_id)

        @get(_paths("/extendedAgentCard"), **common_kwargs)
        async def a2a_rest_extended_agent_card(
            request: "Request[Any, Any, Any]",
        ) -> "Response[Any]":
            return await rest_transport.extended_agent_card(request)

        @get(f"{base_prefix}/{{tenant:str}}/card", **common_kwargs)
        async def a2a_rest_v03_extended_agent_card(
            request: "Request[Any, Any, Any]",
        ) -> "Response[Any]":
            return await rest_transport.v03_extended_agent_card(request)

        return [
            a2a_rest_message_send,
            a2a_rest_message_stream,
            a2a_rest_task_segment,
            a2a_rest_list_tasks,
            a2a_rest_create_push_config,
            a2a_rest_list_push_configs,
            a2a_rest_get_push_config,
            a2a_rest_delete_push_config,
            a2a_rest_extended_agent_card,
            a2a_rest_v03_extended_agent_card,
        ]

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Register the A2A JSON-RPC, agent card, and optional HTTP+JSON routes on the application.

        Args:
            app_config: The Litestar application configuration being initialized.

        Returns:
            The updated application configuration.
        """
        base_prefix = "" if self.config.path == "/" else self.config.path
        occupied = set(iter_route_paths(app_config.route_handlers))
        collisions = occupied.intersection((self.config.path, self.config.agent_card_path))
        if collisions:
            msg = f"A2A route collision: {', '.join(sorted(collisions))}"
            raise ValueError(msg)

        transport = _JsonRpcTransport(self.request_handler, self.config, self.agent_card)
        card_payload = _public_card(self.agent_card, self.config)
        card_body = to_json(card_payload, as_bytes=True)
        card_etag = f'"{hashlib.sha256(card_body).hexdigest()}"'
        card_headers = {"ETag": card_etag, "Cache-Control": f"public, max-age={self.config.agent_card_max_age}"}
        rpc_opt = dict(self.config.route_opt)
        if self.config.auth is not None:
            rpc_opt["auth"] = self.config.auth
        card_opt = {"exclude_from_auth": True, **self.config.agent_card_route_opt}

        @post(
            [self.config.path, f"{base_prefix}/{{tenant:str}}"],
            guards=self.config.guards,
            middleware=[StreamCleanupMiddleware()],
            opt=self._route_opt_with_asyncapi(rpc_opt, "jsonrpc"),
            status_code=200,
            include_in_schema=self.config.include_in_schema,
        )
        async def a2a_endpoint(
            request: "Request[Any, Any, Any]",
        ) -> "ServerSentEvent":
            result = await transport.handle(request)
            if isinstance(result, Response):
                return cast("ServerSentEvent", result)
            return cast("ServerSentEvent", Response(content=result, media_type=MediaType.JSON))

        @get(
            self.config.agent_card_path,
            include_in_schema=self.config.include_in_schema,
            opt=card_opt,
        )
        async def agent_card(request: "Request[Any, Any, Any]") -> "Response[bytes]":
            if _etag_matches(request.headers.get("if-none-match", ""), card_etag):
                return Response(content=b"", status_code=HTTP_304_NOT_MODIFIED, headers=card_headers)
            return Response(content=card_body, media_type=MediaType.JSON, headers=card_headers)

        app_config.route_handlers.extend((a2a_endpoint, agent_card))
        if self.config.enable_http_json:
            rest_transport = _HttpJsonTransport(transport)
            app_config.route_handlers.extend(self._build_http_json_handlers(rest_transport, base_prefix, rpc_opt))
        app_config.lifespan.append(self._lifespan)
        return app_config

    @asynccontextmanager
    async def _lifespan(self, app: "Litestar") -> "AsyncIterator[None]":
        """Close the A2A request handler cleanly when the application shuts down."""
        try:
            yield
        finally:
            await self.on_shutdown(app)

    async def on_shutdown(self, app: "Litestar") -> "None":
        """Close the A2A request handler if it defines an `aclose` coroutine or method.

        Args:
            app: The shutting-down Litestar application instance.
        """
        del app
        close = getattr(self.request_handler, "aclose", None)
        if close is not None:
            result = close()
            if isawaitable(result):
                await result

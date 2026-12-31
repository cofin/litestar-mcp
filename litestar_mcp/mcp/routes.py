# ruff: noqa: PLR0911
"""MCP Streamable HTTP JSON-RPC and SSE transport for Litestar applications."""

import asyncio
import base64
import binascii
import contextlib
import inspect
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
from litestar import Controller, Litestar, MediaType, Request, Response, delete, get, post
from litestar.di import NamedDependency  # noqa: TC002
from litestar.exceptions import SerializationException
from litestar.handlers import HTTPRouteHandler
from litestar.response import ServerSentEvent, ServerSentEventMessage
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_202_ACCEPTED,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_405_METHOD_NOT_ALLOWED,
    HTTP_406_NOT_ACCEPTABLE,
    HTTP_503_SERVICE_UNAVAILABLE,
)

from litestar_mcp._compat import get_handler_body_field
from litestar_mcp.core._streaming import StreamCleanupMiddleware, add_stream_cleanup, start_stream
from litestar_mcp.core.jsonrpc import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JSONRPCError,
    JSONRPCErrorException,
    JSONRPCRouter,
    error_response,
    parse_request,
)
from litestar_mcp.core.schema_builder import cached_mcp_header_fields_for_handler, iter_mcp_header_fields
from litestar_mcp.core.serialization import from_json, to_json
from litestar_mcp.core.sse import LOG_LEVEL_SEVERITY, StreamLimitExceeded, log_level_allows
from litestar_mcp.mcp.config import SUPPORTED_PROTOCOL_VERSIONS, MCPConfig
from litestar_mcp.mcp.registry import PromptRegistration, Registry, evaluate_subscription_authorizer
from litestar_mcp.mcp.service import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    MCPHandlerService,
    MCPRequestContext,
    get_session_store,
)
from litestar_mcp.mcp.skills import SkillCatalog  # noqa: TC001
from litestar_mcp.mcp.tasks import MCPTaskStore  # noqa: TC001
from litestar_mcp.mcp.ui.a2ui import extract_a2ui_renderer_capabilities, extract_a2ui_renderer_data_model
from litestar_mcp.utils import get_handler_function, get_mcp_metadata
from litestar_mcp.utils.handler_signature import (
    get_advertised_handler_parameters,
    get_typed_tool_parameters,
    resolve_tool_argument_aliases,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from anyio.streams.memory import MemoryObjectSendStream

    from litestar_mcp.core.jsonrpc import JSONRPCRequest
    from litestar_mcp.mcp.service import MCPSession

__all__ = (
    "HEADER_MISMATCH",
    "MCP_METHOD_HEADER",
    "MCP_NAME_HEADER",
    "MCP_OWNER_ID_SCOPE_KEY",
    "MCP_PROTOCOL_VERSION",
    "MCP_PROTOCOL_VERSION_HEADER",
    "MCP_SESSION_ID_HEADER",
    "MISSING_REQUIRED_CLIENT_CAPABILITY",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "UNSUPPORTED_PROTOCOL_VERSION",
    "MCPController",
    "decode_mcp_header_value",
    "encode_mcp_header_value",
    "validate_mcp_request_headers",
)

MCP_PROTOCOL_VERSION = "2026-07-28"
MCP_FALLBACK_SESSION_VERSION = "2025-11-25"
MCP_PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
"""HTTP header carrying the stateful `2025-*` Streamable HTTP session identifier."""
MCP_METHOD_HEADER = "Mcp-Method"
MCP_NAME_HEADER = "Mcp-Name"
MCP_OWNER_ID_SCOPE_KEY = "litestar_mcp.owner_id"

HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

MCP_NAME_FIELDS = {
    "tools/call": "name",
    "resources/read": "uri",
    "prompts/get": "name",
    "tasks/get": "taskId",
    "tasks/update": "taskId",
    "tasks/cancel": "taskId",
    "skills/get": "uri",
    "resources/directory/read": "uri",
}
_MODERN_DISALLOWED_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "resources/subscribe",
        "resources/unsubscribe",
        "logging/setLevel",
        "tasks/list",
        "tasks/result",
    }
)
_MODERN_2026_META_KEYS = frozenset(
    {
        "io.modelcontextprotocol/protocolVersion",
        "io.modelcontextprotocol/clientCapabilities",
        "io.modelcontextprotocol/clientInfo",
        "io.modelcontextprotocol/logLevel",
        "io.modelcontextprotocol/subscriptionId",
    }
)
_CACHEABLE_METHODS = {
    "server/discover",
    "tools/list",
    "resources/list",
    "resources/templates/list",
    "resources/read",
    "prompts/list",
    "skills/list",
    "skills/get",
}
_BASE64_PREFIX = "=?base64?"
_BASE64_SUFFIX = "?="
_MIN_VISIBLE_ASCII = 0x20
_MAX_VISIBLE_ASCII = 0x7E


def encode_mcp_header_value(value: "str") -> "str":
    """Encode header value with the MCP ``=?base64?...`` sentinel when needed for safe HTTP transport."""
    if (
        value
        and value == value.strip()
        and all(_MIN_VISIBLE_ASCII <= ord(char) <= _MAX_VISIBLE_ASCII for char in value)
        and not value.startswith(_BASE64_PREFIX)
    ):
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"{_BASE64_PREFIX}{encoded}{_BASE64_SUFFIX}"


def decode_mcp_header_value(value: "str") -> "str":
    """Decode the MCP Base64 sentinel encoding, returning plain values unchanged."""
    if not (value.startswith(_BASE64_PREFIX) and value.endswith(_BASE64_SUFFIX)):
        return value
    if len(value) < len(_BASE64_PREFIX) + len(_BASE64_SUFFIX):
        msg = "Invalid MCP Base64 header value"
        raise ValueError(msg)
    payload = value[len(_BASE64_PREFIX) : -len(_BASE64_SUFFIX)]
    try:
        return base64.b64decode(payload, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        msg = "Invalid MCP Base64 header value"
        raise ValueError(msg) from exc


_POST_SUPPORTS_HANDLER_CLASS: bool = "handler_class" in inspect.signature(post).parameters


class _MCPPostHandler(HTTPRouteHandler):
    """POST route handler capturing the owning Litestar app during registration."""

    def on_registration(self, *args: "Any", **kwargs: "Any") -> "None":
        """Bind the owning Litestar app onto mounted LitestarMCP plugins."""
        super().on_registration(*args, **kwargs)
        app = kwargs.get("app")
        if app is None:
            for arg in args:
                if isinstance(arg, Litestar):
                    app = arg
                    break
        if isinstance(app, Litestar):
            for plugin in getattr(app.plugins, "init", ()):
                bind_app = getattr(plugin, "_bind_app", None)
                if callable(bind_app):
                    bind_app(app)


def _mcp_post(*args: "Any", **kwargs: "Any") -> "Callable[[Callable[..., Any]], HTTPRouteHandler]":
    """Wrap Litestar ``post`` with ``handler_class=_MCPPostHandler`` on Litestar 3."""
    if _POST_SUPPORTS_HANDLER_CLASS:
        kwargs["handler_class"] = _MCPPostHandler
    return cast("Callable[[Callable[..., Any]], HTTPRouteHandler]", post(*args, **kwargs))


class MCPController(Controller):
    """MCP JSON-RPC Streamable HTTP controller."""

    @get("/", name="mcp_get", status_code=HTTP_200_OK, middleware=[StreamCleanupMiddleware()])
    async def stream_events(
        self,
        request: "Request[Any, Any, Any]",
        config: "NamedDependency[MCPConfig]",
        registry: "NamedDependency[Registry]",
    ) -> "ServerSentEvent":
        """Open a server-initiated SSE notification stream for pre-`2026-07-28` MCP clients."""
        return cast("ServerSentEvent", await _stream_events_response(request, config, registry))

    @delete(
        "/",
        name="mcp_delete",
        status_code=HTTP_200_OK,
    )
    async def terminate_session(
        self,
        request: "Request[Any, Any, Any]",
        config: "NamedDependency[MCPConfig]",
        registry: "NamedDependency[Registry]",
    ) -> "Response[Any]":
        """Terminate an active `2025-*` MCP session or acknowledge stateless termination."""
        header_error = validate_mcp_request_headers(request, config)
        if header_error is not None:
            return header_error
        header_version = _header_protocol_version(request)
        if header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
            return _unsupported_version_error(None, header_version)
        if header_version == MCP_PROTOCOL_VERSION:
            response: Response[Any] = Response(content=b"", status_code=HTTP_204_NO_CONTENT, media_type=MediaType.TEXT)
            response.headers[MCP_PROTOCOL_VERSION_HEADER] = MCP_PROTOCOL_VERSION
            return response

        raw_session_id = request.headers.get(MCP_SESSION_ID_HEADER)
        if raw_session_id is None:
            response = Response(content=b"", status_code=HTTP_204_NO_CONTENT, media_type=MediaType.TEXT)
            response.headers[MCP_PROTOCOL_VERSION_HEADER] = header_version or MCP_PROTOCOL_VERSION
            return response

        sid = raw_session_id.strip()
        owner_id = _request_owner_id(request)
        session_store = get_session_store(request.app, config)
        session = await session_store.get(sid, owner_id)
        if session is None or not await session_store.delete(sid, owner_id):
            return _session_not_found_error(None, protocol_version=header_version or MCP_PROTOCOL_VERSION)

        await _close_registry_session_streams(registry, sid)
        response = Response(content=b"", status_code=HTTP_204_NO_CONTENT, media_type=MediaType.TEXT)
        response.headers[MCP_PROTOCOL_VERSION_HEADER] = header_version or session.protocol_version
        return response

    @_mcp_post("/", name="mcp_jsonrpc", status_code=HTTP_200_OK, middleware=[StreamCleanupMiddleware()])
    async def handle_jsonrpc(
        self,
        request: "Request[Any, Any, Any]",
        config: "NamedDependency[MCPConfig]",
        discovered_tools: "NamedDependency[dict[str, Any]]",
        discovered_resources: "NamedDependency[dict[str, Any]]",
        discovered_prompts: "NamedDependency[dict[str, PromptRegistration]]",
        registry: "NamedDependency[Registry]",
        task_store: "NamedDependency[MCPTaskStore | None]" = None,
        skill_catalog: "NamedDependency[SkillCatalog | None]" = None,
    ) -> "ServerSentEvent":
        """Validate and dispatch one MCP JSON-RPC request or notification."""
        return cast(
            "ServerSentEvent",
            await _handle_jsonrpc_response(
                request,
                config,
                discovered_tools,
                discovered_resources,
                discovered_prompts,
                registry,
                task_store=task_store,
                skill_catalog=skill_catalog,
            ),
        )


async def _stream_events_response(
    request: "Request[Any, Any, Any]",
    config: "MCPConfig",
    registry: "Registry",
) -> "Response[Any]":
    header_error = validate_mcp_request_headers(request, config)
    if header_error is not None:
        return header_error
    header_version = _header_protocol_version(request)
    if not config.enable_get_sse or header_version == MCP_PROTOCOL_VERSION:
        return _method_not_allowed()
    if header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _unsupported_version_error(None, header_version)
    accept_mode = _accepts_sse(request.headers.get("accept"))
    if accept_mode == "missing_or_wildcard":
        ver = _supported_header_version(header_version) or MCP_PROTOCOL_VERSION
        return _method_not_allowed(protocol_version=ver)
    if accept_mode == "incompatible":
        return _error(
            None,
            code=INVALID_REQUEST,
            message="Not Acceptable: Accept header must include text/event-stream",
            status_code=HTTP_406_NOT_ACCEPTABLE,
            protocol_version=_supported_header_version(header_version) or MCP_FALLBACK_SESSION_VERSION,
        )

    owner_id = _request_owner_id(request)
    session: MCPSession | None = None
    raw_session_id = request.headers.get(MCP_SESSION_ID_HEADER)
    if raw_session_id is not None:
        session = await get_session_store(request.app, config).get(raw_session_id.strip(), owner_id)
        if session is None:
            return _session_not_found_error(
                None,
                protocol_version=header_version or MCP_FALLBACK_SESSION_VERSION,
            )

    _sync_session_logging(registry, config, session)

    notifications = (
        {"resourceSubscriptions": list(session.subscriptions)}
        if session is not None and session.subscriptions
        else None
    )
    fallback_version = session.protocol_version if session is not None else MCP_FALLBACK_SESSION_VERSION
    resolved_version = header_version or fallback_version
    try:
        stream_id, stream = await registry.subscription_manager.open_session_stream(
            session_id=session.session_id if session is not None else None,
            owner_id=owner_id,
            notifications=notifications,
            authorize=_make_subscription_authorizer(request, config),
        )
    except StreamLimitExceeded as exc:
        return _error(
            None,
            code=INVALID_PARAMS,
            message=str(exc),
            status_code=HTTP_503_SERVICE_UNAVAILABLE,
            protocol_version=resolved_version,
        )
    return _stream_subscription_events(
        request.scope,
        stream_id,
        stream,
        registry,
        config,
        protocol_version=resolved_version,
    )


async def _handle_jsonrpc_response(
    request: "Request[Any, Any, Any]",
    config: "MCPConfig",
    discovered_tools: "dict[str, Any]",
    discovered_resources: "dict[str, Any]",
    discovered_prompts: "dict[str, PromptRegistration]",
    registry: "Registry",
    *,
    task_store: "MCPTaskStore | None" = None,
    skill_catalog: "SkillCatalog | None" = None,
) -> "Response[Any]":
    header_error = validate_mcp_request_headers(request, config)
    if header_error is not None:
        return header_error
    try:
        raw = from_json(await request.body())
    except (SerializationException, ValueError):
        return _error(None, code=PARSE_ERROR, message="Parse error", status_code=HTTP_400_BAD_REQUEST)

    header_version = _header_protocol_version(request)
    if isinstance(raw, dict):
        raw_method = raw.get("method")
        if (
            raw.get("jsonrpc") == "2.0"
            and "id" not in raw
            and isinstance(raw_method, str)
            and raw_method.startswith("notifications/")
        ):
            return await _handle_client_notification(request, config, header_version)
        request_id = raw.get("id")
        if not (
            isinstance(request_id, str)
            or type(request_id) is int
            or (isinstance(request_id, float) and request_id.is_integer())
        ):
            return _error(
                None,
                code=INVALID_REQUEST,
                message="MCP request id must be a string or integer",
                status_code=HTTP_400_BAD_REQUEST,
            )

    try:
        rpc_request = parse_request(raw)
    except JSONRPCErrorException as exc:
        return _error(
            raw.get("id") if isinstance(raw, dict) else None,
            code=exc.error.code,
            message=exc.error.message,
            data=exc.error.data,
            status_code=HTTP_400_BAD_REQUEST,
        )

    is_modern_2026 = _is_modern_2026_rpc(request, rpc_request)
    metadata_error = _request_metadata_error(
        request,
        rpc_request,
        discovered_tools,
        is_modern_2026=is_modern_2026,
        has_transforms=_has_reshaping_transforms(registry.transforms),
    )
    if metadata_error is not None:
        return metadata_error

    session, session_error = await _resolve_post_session(
        request,
        rpc_request,
        config,
        header_version=header_version,
        is_modern_2026=is_modern_2026,
    )
    if session_error is not None:
        return session_error
    _sync_session_logging(registry, config, session)
    if rpc_request.method == "subscriptions/listen":
        return await _subscription_response(request, rpc_request, registry, config, task_store=task_store)

    router = _ensure_router(
        request.app,
        config,
        discovered_tools,
        discovered_resources,
        discovered_prompts,
        registry,
        task_store,
        skill_catalog,
    )
    if rpc_request.method not in router.methods:
        fallback_err_version = session.protocol_version if session is not None else MCP_PROTOCOL_VERSION
        err_version = MCP_PROTOCOL_VERSION if is_modern_2026 else (header_version or fallback_err_version)
        return _error(
            rpc_request.id,
            code=METHOD_NOT_FOUND,
            message=f"Method not found: {rpc_request.method}",
            status_code=HTTP_404_NOT_FOUND,
            protocol_version=err_version,
        )
    if _progress_token(rpc_request) is not None and rpc_request.method != "initialize":
        return _progress_response(request, rpc_request, router, config, registry, session=session)
    return await _dispatch_jsonrpc_response(
        request,
        rpc_request,
        router,
        config,
        registry,
        is_modern_2026=is_modern_2026,
        session=session,
    )


def _error(
    request_id: "Any",
    *,
    code: "int",
    message: "str",
    status_code: "int",
    data: "Any | None" = None,
    protocol_version: "str" = MCP_PROTOCOL_VERSION,
) -> "Response[Any]":
    response = Response(
        content=error_response(request_id, JSONRPCError(code=code, message=message, data=data)),
        status_code=status_code,
        media_type=MediaType.JSON,
    )
    response.headers[MCP_PROTOCOL_VERSION_HEADER] = protocol_version
    return response


def _unsupported_version_error(request_id: "Any", requested: "str") -> "Response[Any]":
    return _error(
        request_id,
        code=UNSUPPORTED_PROTOCOL_VERSION,
        message=f"Unsupported protocol version: {requested}",
        status_code=HTTP_400_BAD_REQUEST,
        data={
            "supported": list(SUPPORTED_PROTOCOL_VERSIONS),
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "requested": requested,
        },
    )


def _session_not_found_error(
    request_id: "Any",
    *,
    protocol_version: "str" = MCP_PROTOCOL_VERSION,
) -> "Response[Any]":
    return _error(
        request_id,
        code=INVALID_PARAMS,
        message="Session not found or expired",
        status_code=HTTP_404_NOT_FOUND,
        protocol_version=protocol_version,
    )


def _method_not_allowed(*, protocol_version: "str" = MCP_PROTOCOL_VERSION) -> "Response[Any]":
    response = _error(
        None,
        code=INVALID_REQUEST,
        message="Method Not Allowed",
        status_code=HTTP_405_METHOD_NOT_ALLOWED,
        protocol_version=protocol_version,
    )
    response.headers["Allow"] = "POST, DELETE"
    return response


def _header_protocol_version(request: "Request[Any, Any, Any]") -> "str | None":
    raw = request.headers.get(MCP_PROTOCOL_VERSION_HEADER)
    return raw.strip() if raw is not None else None


def _supported_header_version(header_version: "str | None") -> "str | None":
    return header_version if header_version is not None and header_version in SUPPORTED_PROTOCOL_VERSIONS else None


def _accepts_sse(accept_header: "str | None") -> "Literal['sse', 'missing_or_wildcard', 'incompatible']":
    """Classify an HTTP `Accept` header for `GET` SSE negotiation."""
    if accept_header is None or not accept_header.strip():
        return "missing_or_wildcard"
    saw_non_wildcard = False
    saw_rejected_sse = False
    for raw_item in accept_header.split(","):
        item = raw_item.strip()
        if not item:
            continue
        parts = [part.strip() for part in item.split(";")]
        media_range = parts[0].lower()
        quality = 1.0
        q_invalid = False
        for param in parts[1:]:
            if "=" not in param:
                continue
            key, raw_val = param.split("=", 1)
            if key.strip().lower() == "q":
                try:
                    quality = float(raw_val.strip())
                except ValueError:
                    q_invalid = True
                break
        if q_invalid or not (0.0 <= quality <= 1.0):
            saw_non_wildcard = True
            continue
        if media_range == "text/event-stream":
            if quality > 0.0:
                return "sse"
            saw_rejected_sse = True
        elif media_range != "*/*" or quality == 0.0:
            saw_non_wildcard = True
    if saw_rejected_sse or saw_non_wildcard:
        return "incompatible"
    return "missing_or_wildcard"


def _request_origin(request: "Request[Any, Any, Any]") -> "str":
    return f"{request.url.scheme}://{request.url.netloc}"


def _host_matches_pattern(host: "str", pattern: "str") -> "bool":
    """Return whether normalized lowercase `host` matches exact `pattern` or `hostname:*`."""
    if host == pattern:
        return True
    if not pattern.endswith(":*"):
        return False
    expected_hostname = pattern[:-2]
    if not expected_hostname:
        return False
    is_bracketed_ipv6 = expected_hostname.startswith("[") and expected_hostname.endswith("]")
    if not is_bracketed_ipv6 and ":" in expected_hostname:
        return False
    prefix = f"{expected_hostname}:"
    if not host.startswith(prefix):
        return False
    port = host[len(prefix) :]
    return bool(port) and port.isascii() and port.isdigit()


def validate_mcp_request_headers(
    request: "Request[Any, Any, Any]",
    config: "MCPConfig",
) -> "Response[Any] | None":
    """Validate inbound MCP `Host` and `Origin` headers against `MCPConfig` allowlists."""
    return _validate_host(request, config) or _validate_origin(request, config)


def _validate_host(request: "Request[Any, Any, Any]", config: "MCPConfig") -> "Response[Any] | None":
    """Reject missing or disallowed `Host` headers when `config.allowed_hosts` is configured."""
    if config.allowed_hosts is None:
        return None
    raw_host = request.headers.get("host")
    if raw_host is None:
        return _error(
            None,
            code=INVALID_PARAMS,
            message="Host not allowed",
            status_code=HTTP_403_FORBIDDEN,
        )
    host = raw_host.strip().lower()
    if host and not any(ch.isspace() or ord(ch) < _MIN_VISIBLE_ASCII or ord(ch) > _MAX_VISIBLE_ASCII for ch in host):
        for raw_pattern in config.allowed_hosts:
            if _host_matches_pattern(host, raw_pattern.strip().lower()):
                return None
    return _error(
        None,
        code=INVALID_PARAMS,
        message="Host not allowed",
        status_code=HTTP_403_FORBIDDEN,
    )


def _validate_origin(request: "Request[Any, Any, Any]", config: "MCPConfig") -> "Response[Any] | None":
    """Reject a present Origin unless it is same-origin or explicitly allowed."""
    origin = request.headers.get("origin")
    if origin is None:
        return None
    allowed = set(config.allowed_origins or ())
    allowed.add(_request_origin(request))
    if origin in allowed:
        return None
    return _error(
        None,
        code=INVALID_PARAMS,
        message="Origin not allowed",
        status_code=HTTP_403_FORBIDDEN,
    )


def _is_modern_2026_rpc(request: "Request[Any, Any, Any]", rpc_request: "JSONRPCRequest") -> "bool":
    header_version = _header_protocol_version(request)
    if (
        rpc_request.method == "server/discover"
        or header_version == MCP_PROTOCOL_VERSION
        or (header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS)
    ):
        return True
    if request.headers.get(MCP_METHOD_HEADER) is not None or request.headers.get(MCP_NAME_HEADER) is not None:
        return True
    if (
        rpc_request.method == "initialize"
        or header_version is not None
        or request.headers.get(MCP_SESSION_ID_HEADER) is not None
    ):
        return False
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    meta = params.get("_meta")
    return isinstance(meta, dict) and any(k in _MODERN_2026_META_KEYS for k in meta)


def _has_reshaping_transforms(transforms: "Sequence[Any]") -> "bool":
    """Return whether any registered transform can rename tools or reshape arguments."""
    if not transforms:
        return False
    from litestar_mcp.mcp.transforms import VersionFilter, Visibility

    return any(not isinstance(transform, (Visibility, VersionFilter)) for transform in transforms)


def _request_metadata_error(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    discovered_tools: "dict[str, Any]",
    *,
    is_modern_2026: "bool | None" = None,
    has_transforms: "bool" = False,
) -> "Response[Any] | None":
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    meta = params.get("_meta")
    if "_meta" in params and not isinstance(meta, dict):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="Missing or invalid params._meta",
            status_code=HTTP_400_BAD_REQUEST,
            protocol_version=_supported_header_version(_header_protocol_version(request)) or MCP_PROTOCOL_VERSION,
        )

    modern = _is_modern_2026_rpc(request, rpc_request) if is_modern_2026 is None else is_modern_2026
    if not modern:
        return None

    header_version = _header_protocol_version(request)
    if header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _unsupported_version_error(rpc_request.id, header_version)
    raw_header_method = request.headers.get(MCP_METHOD_HEADER)
    raw_header_name = request.headers.get(MCP_NAME_HEADER)
    header_method = raw_header_method.strip() if raw_header_method is not None else None
    body_version = meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
    client_capabilities = meta.get("io.modelcontextprotocol/clientCapabilities") if isinstance(meta, dict) else None

    if not isinstance(meta, dict):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="Missing or invalid params._meta",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if not isinstance(body_version, str) or not isinstance(client_capabilities, dict):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="Missing required MCP request metadata",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if header_version != body_version:
        return _error(
            rpc_request.id,
            code=HEADER_MISMATCH,
            message="MCP-Protocol-Version header does not match request metadata",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if header_method != rpc_request.method:
        return _error(
            rpc_request.id,
            code=HEADER_MISMATCH,
            message="Mcp-Method header does not match request method",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if rpc_request.method in _MODERN_DISALLOWED_METHODS:
        return _error(
            rpc_request.id,
            code=METHOD_NOT_FOUND,
            message=f"Method not found: {rpc_request.method}",
            status_code=HTTP_404_NOT_FOUND,
        )
    if "io.modelcontextprotocol/logLevel" in meta:
        meta_level = meta["io.modelcontextprotocol/logLevel"]
        if not isinstance(meta_level, str) or meta_level not in LOG_LEVEL_SEVERITY:
            return _error(
                rpc_request.id,
                code=INVALID_PARAMS,
                message="Invalid io.modelcontextprotocol/logLevel",
                status_code=HTTP_400_BAD_REQUEST,
            )

    name_field = MCP_NAME_FIELDS.get(rpc_request.method)
    if name_field is not None:
        body_name = params.get(name_field)
        try:
            decoded_name = decode_mcp_header_value(raw_header_name.strip()) if raw_header_name is not None else None
        except ValueError as exc:
            return _error(
                rpc_request.id,
                code=HEADER_MISMATCH,
                message=str(exc),
                status_code=HTTP_400_BAD_REQUEST,
            )
        if not isinstance(body_name, str) or decoded_name != body_name:
            return _error(
                rpc_request.id,
                code=HEADER_MISMATCH,
                message="Mcp-Name header does not match request parameters",
                status_code=HTTP_400_BAD_REQUEST,
            )
    if rpc_request.method != "tools/call" or has_transforms:
        return None
    return _param_header_error(request, rpc_request, discovered_tools)


def _param_header_error(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    discovered_tools: "dict[str, Any]",
) -> "Response[Any] | None":
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    tool_name = params.get("name")
    handler = discovered_tools.get(tool_name) if isinstance(tool_name, str) else None
    if handler is None:
        return None
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        return None
    fn = get_handler_function(handler)
    metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
    explicit_schema = metadata.get("input_schema")
    header_fields = (
        iter_mcp_header_fields(explicit_schema)
        if isinstance(explicit_schema, dict)
        else cached_mcp_header_fields_for_handler(handler)
    )
    if not header_fields:
        return None
    normalized_arguments: dict[str, Any] = dict(arguments)
    if not (getattr(handler, "opt", None) or {}).get("_mcp_raw_tool_args"):
        is_typed_tool = get_typed_tool_parameters(handler) is not None
        advertised_params = get_advertised_handler_parameters(handler)
        resolved_args, consumed, _ = resolve_tool_argument_aliases(
            arguments,
            advertised_params,
            typed_tool=is_typed_tool,
        )
        normalized_arguments = {key: value for key, value in arguments.items() if key not in consumed}
        normalized_arguments.update(resolved_args)
        body_field = get_handler_body_field(handler)
        body_name = getattr(body_field, "name", None) if body_field is not None else None
        if not is_typed_tool and body_name is not None and body_name not in normalized_arguments:
            scalar_names = {param.wire_name for param in advertised_params if param.python_name != body_name}
            flattened_data = {key: value for key, value in normalized_arguments.items() if key not in scalar_names}
            if flattened_data:
                normalized_arguments[body_name] = flattened_data
    for path, custom_name, _property_schema in header_fields:
        value: Any = normalized_arguments
        present = True
        for part in path:
            if not isinstance(value, dict) or part not in value:
                present = False
                break
            value = value[part]
        header_value = request.headers.get(f"Mcp-Param-{custom_name}")
        if not present or value is None:
            if header_value is None:
                continue
        elif header_value is not None:
            try:
                decoded_value = decode_mcp_header_value(header_value.strip())
            except ValueError:
                decoded_value = None
            expected = ("true" if value else "false") if isinstance(value, bool) else str(value)
            if decoded_value == expected:
                continue
        return _error(
            rpc_request.id,
            code=HEADER_MISMATCH,
            message=f"Mcp-Param-{custom_name} header does not match request arguments",
            status_code=HTTP_400_BAD_REQUEST,
        )
    return None


def _non_empty_subject(value: "Any") -> "str | None":
    if value is None or isinstance(value, bool) or callable(value):
        return None
    text = value.strip() if isinstance(value, str) else str(value).strip()
    return text or None


def _extract_subject_from_identity(obj: "Any") -> "str | None":
    if obj is None:
        return None
    candidates = [obj]
    nested = obj.get("user") if isinstance(obj, dict) else getattr(obj, "user", None)
    if nested is not None and nested is not obj:
        candidates.append(nested)
    for candidate in candidates:
        if isinstance(candidate, dict):
            for key in ("id", "sub", "account_id", "subject"):
                subject = _non_empty_subject(candidate.get(key))
                if subject is not None:
                    return subject
        else:
            for attribute in ("id", "sub", "account_id", "subject"):
                subject = _non_empty_subject(getattr(candidate, attribute, None))
                if subject is not None:
                    return subject
    return None


def _request_subject(request: "Request[Any, Any, Any]") -> "str | None":
    auth = request.scope.get("auth")
    if isinstance(auth, dict):
        sub = auth.get("sub")
        if isinstance(sub, str) and sub.strip():
            return sub.strip()
    elif auth is not None:
        auth_subject = _non_empty_subject(getattr(auth, "subject", None))
        if auth_subject is not None:
            return auth_subject
        principal_subject = _extract_subject_from_identity(getattr(auth, "principal", None))
        if principal_subject is not None:
            return principal_subject
    sec_ctx = request.scope.get("litestar_security")
    if sec_ctx is not None and not isinstance(sec_ctx, dict):
        ctx_subject = _extract_subject_from_identity(getattr(sec_ctx, "principal", None))
        if ctx_subject is not None:
            return ctx_subject
    return _extract_subject_from_identity(request.scope.get("user"))


def _request_owner_id(request: "Request[Any, Any, Any]") -> "str | None":
    scope_state = request.scope.get("state")
    if isinstance(scope_state, Mapping):
        explicit_owner = scope_state.get(MCP_OWNER_ID_SCOPE_KEY)
        if explicit_owner is not None:
            return str(explicit_owner)
    sub = _request_subject(request)
    return f"user:{sub}" if sub is not None else None


async def _handle_client_notification(
    request: "Request[Any, Any, Any]",
    config: "MCPConfig",
    header_version: "str | None",
) -> "Response[Any]":
    if header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _unsupported_version_error(None, header_version)
    session: MCPSession | None = None
    if header_version != MCP_PROTOCOL_VERSION:
        raw_session_id = request.headers.get(MCP_SESSION_ID_HEADER)
        if raw_session_id is not None:
            session = await get_session_store(request.app, config).get(
                raw_session_id.strip(),
                _request_owner_id(request),
            )
            if session is None:
                return _session_not_found_error(None, protocol_version=header_version or MCP_PROTOCOL_VERSION)
    fallback_version = session.protocol_version if session is not None else MCP_PROTOCOL_VERSION
    resolved_version = _supported_header_version(header_version) or fallback_version
    response: Response[Any] = Response(content=b"", status_code=HTTP_202_ACCEPTED, media_type=MediaType.TEXT)
    response.headers[MCP_PROTOCOL_VERSION_HEADER] = resolved_version
    return response


async def _resolve_post_session(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    config: "MCPConfig",
    *,
    header_version: "str | None",
    is_modern_2026: "bool",
) -> "tuple[MCPSession | None, Response[Any] | None]":
    if is_modern_2026 or rpc_request.method == "initialize":
        return None, None
    raw_session_id = request.headers.get(MCP_SESSION_ID_HEADER)
    if raw_session_id is None:
        return None, None
    session = await get_session_store(request.app, config).get(raw_session_id.strip(), _request_owner_id(request))
    if session is None:
        err_version = _supported_header_version(header_version) or MCP_PROTOCOL_VERSION
        return None, _session_not_found_error(rpc_request.id, protocol_version=err_version)
    return session, None


def _sync_session_logging(registry: "Registry", config: "MCPConfig", session: "MCPSession | None") -> "None":
    if not config.logging or not registry.has_subscription_manager:
        return
    manager = registry.subscription_manager
    manager.set_default_log_level(config.default_log_level)
    if session is not None and session.log_level is not None and session.log_level in LOG_LEVEL_SEVERITY:
        manager.set_session_log_level(session.session_id, session.log_level)


async def _close_registry_session_streams(registry: "Registry", session_id: "str") -> "None":
    if not registry.has_subscription_manager:
        return
    await registry.subscription_manager.close_session(session_id)


def _make_subscription_authorizer(
    request: "Request[Any, Any, Any]",
    config: "MCPConfig",
) -> "Callable[[str, dict[str, Any]], Awaitable[bool]] | None":
    authorizer = config.subscription_authorizer
    if authorizer is None:
        return None

    async def _authorize(method: "str", params: "dict[str, Any]") -> "bool":
        if method != "notifications/resources/updated":
            return True
        uri = params.get("uri")
        if not isinstance(uri, str):
            return False
        return await evaluate_subscription_authorizer(authorizer, request, uri)

    return _authorize


def _progress_token(rpc_request: "JSONRPCRequest") -> "str | int | None":
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    meta = params.get("_meta")
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    return token if isinstance(token, (str, int)) and not isinstance(token, bool) else None


def _resolve_request_logging(
    *,
    meta: "dict[str, Any]",
    owner_id: "str | None",
    config: "MCPConfig",
    registry: "Registry",
    session: "MCPSession | None",
    log_reporter: "Callable[[str, Any, str | None], Awaitable[None]] | None",
) -> "tuple[str | None, Callable[[str, Any, str | None], Awaitable[None]] | None]":
    if not config.logging:
        return None, None
    _sync_session_logging(registry, config, session)
    raw_meta_level = meta.get("io.modelcontextprotocol/logLevel")
    meta_level = raw_meta_level if isinstance(raw_meta_level, str) and raw_meta_level in LOG_LEVEL_SEVERITY else None
    resolved_level: str | None
    if meta_level is not None:
        resolved_level = meta_level
    elif session is not None:
        if session.log_level is not None and session.log_level in LOG_LEVEL_SEVERITY:
            resolved_level = session.log_level
        elif registry.has_subscription_manager:
            resolved_level = registry.subscription_manager.get_session_log_level(
                session.session_id,
                default=config.default_log_level,
            )
        else:
            resolved_level = config.default_log_level
    else:
        resolved_level = None

    if log_reporter is not None:
        return resolved_level, log_reporter

    target_session_id = session.session_id if session is not None else None

    async def _default_log_reporter(level: "str", data: "Any", logger_name: "str | None") -> "None":
        if not registry.has_subscription_manager:
            return
        payload: dict[str, Any] = {"level": level, "data": data}
        if logger_name is not None:
            payload["logger"] = logger_name
        await registry.subscription_manager.publish(
            "notifications/message",
            payload,
            owner_id=owner_id,
            session_id=target_session_id,
            strict_owner=True,
            strict_session=True,
        )

    return resolved_level, _default_log_reporter


def _freeze_request_meta(value: "Any") -> "Any":
    if not isinstance(value, (dict, list)):
        return value
    root: dict[str, Any] = {"v": value}
    stack: list[tuple[Any, Any, Any, bool]] = [(root, "v", value, False)]
    while stack:
        parent, key, current, visited = stack.pop()
        if isinstance(current, dict):
            if visited:
                parent[key] = MappingProxyType(current)
            else:
                copied: dict[Any, Any] = {}
                stack.append((parent, key, copied, True))
                for child_key, item in current.items():
                    if isinstance(item, (dict, list)):
                        stack.append((copied, child_key, item, False))
                    else:
                        copied[child_key] = item
        elif isinstance(current, list):
            if visited:
                parent[key] = tuple(current)
            else:
                copied_list = list(current)
                stack.append((parent, key, copied_list, True))
                for idx, item in enumerate(current):
                    if isinstance(item, (dict, list)):
                        stack.append((copied_list, idx, item, False))
    return root["v"]


def _build_request_context(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    progress_reporter: "Callable[[dict[str, Any]], Awaitable[None]] | None" = None,
    *,
    config: "MCPConfig",
    registry: "Registry",
    session: "MCPSession | None" = None,
    log_reporter: "Callable[[str, Any, str | None], Awaitable[None]] | None" = None,
) -> "MCPRequestContext":
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    raw_meta = params.get("_meta")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    raw_client_info = meta.get("io.modelcontextprotocol/clientInfo")
    client_info: dict[str, Any] | None
    if isinstance(raw_client_info, dict):
        client_info = raw_client_info
    else:
        top_client_info = params.get("clientInfo")
        if isinstance(top_client_info, dict):
            client_info = top_client_info
        elif session is not None and session.client_info is not None:
            client_info = dict(session.client_info)
        else:
            client_info = None
    raw_name = client_info.get("name") if isinstance(client_info, dict) else None
    client_id = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    raw_caps = meta.get("io.modelcontextprotocol/clientCapabilities")
    top_caps = params.get("capabilities")
    request_caps = raw_caps if isinstance(raw_caps, dict) else (top_caps if isinstance(top_caps, dict) else None)
    session_caps = session.client_capabilities if session is not None else None
    client_capabilities: dict[str, Any] | None
    if request_caps is not None:
        client_capabilities = request_caps
    elif session_caps is not None:
        client_capabilities = dict(session_caps)
    else:
        client_capabilities = None
    a2ui_capabilities = extract_a2ui_renderer_capabilities(
        meta=meta,
        client_capabilities=request_caps,
        session_capabilities=session_caps,
    )
    a2ui_data_model = extract_a2ui_renderer_data_model(meta)
    header_version = _header_protocol_version(request)
    body_version = meta.get("io.modelcontextprotocol/protocolVersion")
    if header_version:
        resolved_version = header_version
    elif session is not None:
        resolved_version = session.protocol_version
    elif isinstance(body_version, str) and body_version:
        resolved_version = body_version
    else:
        resolved_version = MCP_PROTOCOL_VERSION
    owner_id = _request_owner_id(request)
    progress_token = _progress_token(rpc_request) if progress_reporter is not None else None
    resolved_log_level, resolved_log_reporter = _resolve_request_logging(
        meta=meta,
        owner_id=owner_id,
        config=config,
        registry=registry,
        session=session,
        log_reporter=log_reporter,
    )

    context = MCPRequestContext(
        client_id=client_id or "anonymous",
        owner_id=owner_id,
        request=request,
        protocol_version=resolved_version,
        client_capabilities=client_capabilities,
        client_info=client_info,
        input_responses=params.get("inputResponses"),
        request_state=params.get("requestState"),
        progress_token=progress_token,
        progress_reporter=progress_reporter,
        session_id=session.session_id if session is not None else None,
        log_level=resolved_log_level,
        log_reporter=resolved_log_reporter,
        meta=_freeze_request_meta(meta) if isinstance(raw_meta, dict) else None,
        a2ui_capabilities=a2ui_capabilities,
        a2ui_data_model=a2ui_data_model,
    )
    setattr(context, "cache_scope", config.cache_scope)
    return context


def _ensure_router(
    app: "Litestar",
    config: "MCPConfig",
    discovered_tools: "dict[str, Any]",
    discovered_resources: "dict[str, Any]",
    discovered_prompts: "dict[str, PromptRegistration]",
    registry: "Registry",
    task_store: "MCPTaskStore | None",
    skill_catalog: "SkillCatalog | None",
) -> "JSONRPCRouter":
    if not hasattr(app.state, "mcp_router"):
        middlewares: list[Any] = list(config.middleware)
        if config.telemetry is not None and config.telemetry.enable_spans:
            from litestar_mcp.mcp.middleware import TelemetryMiddleware

            if not any(isinstance(mw, TelemetryMiddleware) for mw in middlewares):
                middlewares.insert(0, TelemetryMiddleware(telemetry=config.telemetry))

        built = JSONRPCRouter(middleware=middlewares)

        def service() -> "MCPHandlerService":
            return MCPHandlerService(
                config=config,
                discovered_tools=discovered_tools,
                discovered_resources=discovered_resources,
                discovered_prompts=discovered_prompts,
                app_ref=app,
                registry=registry,
                task_store=task_store,
                skill_catalog=skill_catalog,
            )

        MCPHandlerService.register_routes(
            built,
            service,
            task_enabled=task_store is not None and config.task_config is not None,
            skill_catalog=skill_catalog,
            logging_enabled=config.logging,
        )
        app.state.mcp_router = built
    router: JSONRPCRouter = app.state.mcp_router
    return router


def _server_info(app: "Litestar", config: "MCPConfig") -> "dict[str, str]":
    openapi = app.openapi_config
    return {
        "name": config.name or (openapi.title if openapi is not None else "Litestar MCP Server"),
        "version": openapi.version if openapi is not None else "1.0.0",
    }


def _finalize_result(
    payload: "dict[str, Any]",
    *,
    method: "str",
    app: "Litestar",
    config: "MCPConfig",
) -> "None":
    result = payload.get("result")
    if not isinstance(result, dict):
        return
    result.setdefault("resultType", "complete")
    meta = result.setdefault("_meta", {})
    meta.setdefault("io.modelcontextprotocol/serverInfo", _server_info(app, config))
    if method in _CACHEABLE_METHODS:
        result.setdefault("ttlMs", config.cache_ttl_ms)
        result.setdefault("cacheScope", config.cache_scope)


def _notification_unsupported(request_id: "Any") -> "dict[str, Any]":
    return error_response(
        request_id,
        JSONRPCError(code=INVALID_PARAMS, message="Client notifications are not supported over Streamable HTTP"),
    )


async def _dispatch_jsonrpc_response(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    router: "JSONRPCRouter",
    config: "MCPConfig",
    registry: "Registry",
    *,
    is_modern_2026: "bool",
    session: "MCPSession | None",
) -> "Response[Any]":
    app = request.app
    context = _build_request_context(request, rpc_request, config=config, registry=registry, session=session)
    result = await router.dispatch(rpc_request, context)
    if result is None:
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="Client notifications are not supported over Streamable HTTP",
            status_code=HTTP_400_BAD_REQUEST,
            protocol_version=MCP_PROTOCOL_VERSION if is_modern_2026 else context.protocol_version,
        )
    _finalize_result(result, method=rpc_request.method, app=app, config=config)

    created_session_id: str | None = None
    response_version = MCP_PROTOCOL_VERSION if is_modern_2026 else context.protocol_version
    result_payload = result.get("result")
    if rpc_request.method == "initialize" and "error" not in result and isinstance(result_payload, dict):
        negotiated = result_payload.get("protocolVersion")
        if isinstance(negotiated, str):
            response_version = negotiated
            if not is_modern_2026 and negotiated != MCP_PROTOCOL_VERSION:
                created = await get_session_store(app, config).create(
                    protocol_version=negotiated,
                    owner_id=context.owner_id,
                    client_capabilities=context.client_capabilities,
                    client_info=context.client_info,
                )
                created_session_id = created.session_id

    error = result.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    status_code = (
        HTTP_400_BAD_REQUEST
        if error_code
        in {
            INVALID_PARAMS,
            HEADER_MISMATCH,
            MISSING_REQUIRED_CLIENT_CAPABILITY,
            UNSUPPORTED_PROTOCOL_VERSION,
        }
        else HTTP_200_OK
    )
    response = Response(content=result, status_code=status_code, media_type=MediaType.JSON)
    response.headers[MCP_PROTOCOL_VERSION_HEADER] = response_version
    if created_session_id is not None:
        response.headers[MCP_SESSION_ID_HEADER] = created_session_id
    return response


def _make_progress_log_reporter(
    sender: "MemoryObjectSendStream[dict[str, Any]]",
    *,
    config: "MCPConfig",
    registry: "Registry",
    session: "MCPSession | None",
    owner_id: "str | None",
    meta_level: "str | None",
) -> "Callable[[str, Any, str | None], Awaitable[None]] | None":
    if not config.logging:
        return None

    async def _report_log(level: "str", data: "Any", logger_name: "str | None") -> "None":
        payload: dict[str, Any] = {"level": level, "data": data}
        if logger_name is not None:
            payload["logger"] = logger_name
        manager = registry.subscription_manager if registry.has_subscription_manager else None
        if session is not None:
            if manager is not None and (manager.channels is not None or manager.has_session_stream(session.session_id)):
                await manager.publish(
                    "notifications/message",
                    payload,
                    owner_id=owner_id,
                    session_id=session.session_id,
                    strict_owner=True,
                    strict_session=True,
                )
                return
            fallback_level = session.log_level or config.default_log_level
            threshold = meta_level or (
                manager.get_session_log_level(session.session_id, default=fallback_level)
                if manager is not None
                else fallback_level
            )
        else:
            if manager is not None:
                await manager.publish(
                    "notifications/message",
                    payload,
                    owner_id=owner_id,
                    session_id=None,
                    strict_owner=True,
                    strict_session=True,
                )
            threshold = meta_level or config.default_log_level
        if log_level_allows(level, threshold):
            try:
                await sender.send({"jsonrpc": "2.0", "method": "notifications/message", "params": payload})
            except (anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
                raise asyncio.CancelledError from exc

    return _report_log


def _progress_response(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    router: "JSONRPCRouter",
    config: "MCPConfig",
    registry: "Registry",
    session: "MCPSession | None" = None,
) -> "ServerSentEvent":
    """Answer a request carrying a progress token on its own SSE stream.

    Progress notifications are delivered on the response stream of the request
    that supplied the token, followed by that request's JSON-RPC response.
    """
    app = request.app
    base_context = _build_request_context(request, rpc_request, config=config, registry=registry, session=session)
    progress_token = _progress_token(rpc_request)
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    raw_meta = params.get("_meta")
    raw_meta_level = raw_meta.get("io.modelcontextprotocol/logLevel") if isinstance(raw_meta, dict) else None
    meta_level = raw_meta_level if isinstance(raw_meta_level, str) and raw_meta_level in LOG_LEVEL_SEVERITY else None

    async def run(sender: "MemoryObjectSendStream[dict[str, Any]]") -> "dict[str, Any] | None":
        async def report(progress_params: "dict[str, Any]") -> None:
            try:
                await sender.send({"jsonrpc": "2.0", "method": "notifications/progress", "params": progress_params})
            except (anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
                raise asyncio.CancelledError from exc

        progress_log_reporter = _make_progress_log_reporter(
            sender,
            config=config,
            registry=registry,
            session=session,
            owner_id=base_context.owner_id,
            meta_level=meta_level,
        )
        return await router.dispatch(
            rpc_request,
            replace(
                base_context,
                progress_token=progress_token,
                progress_reporter=report,
                log_reporter=progress_log_reporter,
            ),
        )

    owner = start_stream(
        request.scope,
        run,
        capacity=config.stream_queue_capacity,
        cleanup_timeout=config.stream_cleanup_timeout,
    )

    async def event_stream() -> "AsyncGenerator[ServerSentEventMessage, None]":
        try:
            async for message in owner.receiver:
                yield ServerSentEventMessage(data=to_json(message))
            result = await owner.result()
            if result is None:
                result = _notification_unsupported(rpc_request.id)
            _finalize_result(result, method=rpc_request.method, app=app, config=config)
            yield ServerSentEventMessage(data=to_json(result))
        finally:
            await owner.close()

    response = ServerSentEvent(event_stream())
    response.headers[MCP_PROTOCOL_VERSION_HEADER] = base_context.protocol_version
    response.headers["X-Accel-Buffering"] = "no"
    return response


def _stream_subscription_events(
    scope: "Any",
    stream_id: "str",
    stream: "AsyncGenerator[dict[str, Any], None]",
    registry: "Registry",
    config: "MCPConfig",
    *,
    protocol_version: "str" = MCP_PROTOCOL_VERSION,
) -> "ServerSentEvent":
    add_stream_cleanup(scope, lambda: registry.subscription_manager.disconnect(stream_id))

    async def event_stream() -> "AsyncGenerator[ServerSentEventMessage, None]":
        next_message = asyncio.create_task(stream.__anext__())
        try:
            while True:
                done, _ = await asyncio.wait(
                    {next_message},
                    timeout=config.subscription_keepalive_seconds,
                )
                if not done:
                    yield ServerSentEventMessage(comment="keepalive")
                    continue
                try:
                    message = next_message.result()
                except StopAsyncIteration:
                    return
                yield ServerSentEventMessage(data=to_json(message))
                next_message = asyncio.create_task(stream.__anext__())
        finally:
            next_message.cancel()
            with contextlib.suppress(BaseException):
                await next_message
            with anyio.CancelScope(shield=True):
                await registry.subscription_manager.disconnect(stream_id)

    response = ServerSentEvent(event_stream())
    response.headers[MCP_PROTOCOL_VERSION_HEADER] = protocol_version
    response.headers["X-Accel-Buffering"] = "no"
    return response


async def _subscription_response(
    request: "Request[Any, Any, Any]",
    rpc_request: "JSONRPCRequest",
    registry: "Registry",
    config: "MCPConfig",
    *,
    task_store: "MCPTaskStore | None" = None,
) -> "Response[Any]":
    params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
    notifications = params.get("notifications")
    if not isinstance(notifications, dict):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="subscriptions/listen notifications must be an object",
            status_code=HTTP_400_BAD_REQUEST,
        )
    raw_tasks = notifications.get("taskIds")
    if raw_tasks is not None and (
        not isinstance(raw_tasks, list) or any(not isinstance(tid, str) or not tid for tid in raw_tasks)
    ):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="subscriptions/listen taskIds must be a list of non-empty task ID strings",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if isinstance(raw_tasks, list) and len(raw_tasks) > config.max_subscriptions_per_session:
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message=f"subscriptions/listen taskIds exceeds maximum of {config.max_subscriptions_per_session}",
            status_code=HTTP_400_BAD_REQUEST,
        )
    owner_id = _request_owner_id(request)
    if task_store is not None and isinstance(raw_tasks, list):
        for task_id in raw_tasks:
            record = await task_store.peek(task_id)
            if record is None or record.owner_id != owner_id:
                return _error(
                    rpc_request.id,
                    code=INVALID_PARAMS,
                    message="Failed to retrieve task: Task not found",
                    status_code=HTTP_400_BAD_REQUEST,
                )
    raw_resources = notifications.get("resourceSubscriptions")
    if raw_resources is not None and (
        not isinstance(raw_resources, list) or any(not isinstance(uri, str) or not uri for uri in raw_resources)
    ):
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message="subscriptions/listen resourceSubscriptions must be a list of non-empty resource URI strings",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if isinstance(raw_resources, list) and len(raw_resources) > config.max_subscriptions_per_session:
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message=f"subscriptions/listen resourceSubscriptions exceeds maximum of {config.max_subscriptions_per_session}",
            status_code=HTTP_400_BAD_REQUEST,
        )
    if config.subscription_authorizer is not None and isinstance(raw_resources, list):
        for uri in raw_resources:
            if not await evaluate_subscription_authorizer(config.subscription_authorizer, request, uri):
                return _error(
                    rpc_request.id,
                    code=INVALID_PARAMS,
                    message=f"Not authorized to subscribe to resource: {uri}",
                    status_code=HTTP_400_BAD_REQUEST,
                )

    _sync_session_logging(registry, config, None)
    try:
        stream_id, stream = await registry.subscription_manager.open(
            rpc_request.id,
            notifications,
            owner_id=owner_id,
            authorize=_make_subscription_authorizer(request, config),
        )
    except (StreamLimitExceeded, ValueError) as exc:
        return _error(
            rpc_request.id,
            code=INVALID_PARAMS,
            message=str(exc),
            status_code=HTTP_400_BAD_REQUEST,
        )
    return _stream_subscription_events(
        request.scope,
        stream_id,
        stream,
        registry,
        config,
        protocol_version=MCP_PROTOCOL_VERSION,
    )

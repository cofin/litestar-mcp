"""Native Litestar WebSocket and opt-in Streamable HTTP route handlers for ACP."""

import contextlib
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import msgspec
from litestar import Controller, Request, Response, WebSocket, delete, get, post, websocket
from litestar.exceptions import SerializationException, WebSocketDisconnect
from litestar.response import ServerSentEvent, ServerSentEventMessage
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_202_ACCEPTED,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_406_NOT_ACCEPTABLE,
    HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    HTTP_503_SERVICE_UNAVAILABLE,
    WS_1008_POLICY_VIOLATION,
    WS_1009_MESSAGE_TOO_BIG,
)

from litestar_mcp.acp.connection import ACPConnection, _is_valid_request_id
from litestar_mcp.acp.http_transport import (
    ACP_CONNECTION_ID_HEADER,
    ACP_SESSION_ID_HEADER,
    DEFAULT_HTTP_QUEUE_CAPACITY,
)
from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError, SessionNewResult
from litestar_mcp.acp.service import ACPConnectionState
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.core._streaming import StreamCleanupMiddleware, start_stream
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, PARSE_ERROR
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.sse import StreamLimitExceeded

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from anyio.streams.memory import MemoryObjectSendStream
    from litestar.handlers.websocket_handlers import WebsocketRouteHandler

    from litestar_mcp.acp.config import ACPConfig
    from litestar_mcp.acp.http_transport import ACPHTTPConnection, ACPHTTPConnectionManager
    from litestar_mcp.acp.service import ACPService

__all__ = (
    "WebSocketACPTransport",
    "create_acp_http_controller",
    "create_acp_websocket_handler",
)

_MIN_VISIBLE_ASCII = 0x21
_MAX_VISIBLE_ASCII = 0x7E
_DISALLOWED_HOST_CHARS = frozenset({"@", "/", "?", "#"})
_logger = logging.getLogger(__name__)


def _has_invalid_header_chars(value: "str") -> "bool":
    """Return True when `value` contains whitespace or non-visible ASCII characters."""
    return any(ch.isspace() or ord(ch) < _MIN_VISIBLE_ASCII or ord(ch) > _MAX_VISIBLE_ASCII for ch in value)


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


def _parse_host_header(raw_host: "str") -> "tuple[str, int | None] | None":
    """Parse an HTTP `Host` header into a lowercased hostname and optional port."""
    cleaned = raw_host.strip().lower()
    if not cleaned or _has_invalid_header_chars(cleaned) or any(ch in cleaned for ch in _DISALLOWED_HOST_CHARS):
        return None
    try:
        parsed = urlparse(f"//{cleaned}")
        port = parsed.port
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    return hostname, port


def _validate_host_header(
    raw_host: "str",
    parsed_host: "tuple[str, int | None] | None",
    allowed_hosts: "tuple[str, ...]",
) -> "bool":
    """Check an HTTP `Host` header against a non-empty `allowed_hosts` allowlist."""
    if not allowed_hosts:
        return True
    if parsed_host is None:
        return False
    hostname, _ = parsed_host
    bracketed = f"[{hostname}]" if ":" in hostname else hostname
    for entry in allowed_hosts:
        pattern = entry.strip().lower()
        if not pattern:
            continue
        if _host_matches_pattern(raw_host, pattern) or pattern in (hostname, bracketed):
            return True
    return False


def _expected_http_scheme(connection_scheme: "str | None") -> "str | None":
    """Map a Litestar HTTP or WebSocket scheme to its corresponding Origin scheme."""
    if not connection_scheme:
        return None
    lowered = connection_scheme.lower()
    if lowered in ("http", "ws"):
        return "http"
    if lowered in ("https", "wss"):
        return "https"
    return None


def _parse_origin_header(origin_clean: "str") -> "tuple[str, str, int | None] | None":
    """Parse an HTTP `Origin` value into `(scheme, hostname, port)`, or `None` if malformed."""
    if not origin_clean or _has_invalid_header_chars(origin_clean):
        return None
    try:
        parsed_origin = urlparse(origin_clean)
        origin_port = parsed_origin.port
    except ValueError:
        return None
    origin_scheme = parsed_origin.scheme.lower()
    origin_hostname = (parsed_origin.hostname or "").lower()
    has_extra_parts = (
        parsed_origin.username is not None
        or parsed_origin.password is not None
        or bool(parsed_origin.path)
        or bool(parsed_origin.query)
        or bool(parsed_origin.fragment)
    )
    if has_extra_parts or origin_scheme not in ("http", "https") or not origin_hostname:
        return None
    return origin_scheme, origin_hostname, origin_port


def _validate_origin_header(
    raw_origin: "str | None",
    parsed_host: "tuple[str, int | None] | None",
    allowed_origins: "tuple[str, ...]",
    *,
    connection_scheme: "str | None" = None,
) -> "bool":
    """Validate an optional HTTP `Origin` header with fail-closed same-origin fallback."""
    if raw_origin is None:
        return True
    origin_clean = raw_origin.strip()
    parsed_origin = _parse_origin_header(origin_clean)
    if parsed_origin is None:
        return False
    if allowed_origins:
        return origin_clean in allowed_origins
    if parsed_host is None:
        return False
    origin_scheme, origin_hostname, origin_port = parsed_origin
    expected_scheme = _expected_http_scheme(connection_scheme)
    host_hostname, host_port = parsed_host
    effective_origin_port = origin_port if origin_port is not None else (443 if origin_scheme == "https" else 80)
    host_scheme = expected_scheme or origin_scheme
    effective_host_port = host_port if host_port is not None else (443 if host_scheme == "https" else 80)
    return (
        (expected_scheme is None or origin_scheme == expected_scheme)
        and origin_hostname == host_hostname
        and effective_origin_port == effective_host_port
    )


def _validate_websocket_headers(
    socket: "WebSocket[Any, Any, Any]",
    *,
    allowed_hosts: "tuple[str, ...]",
    allowed_origins: "tuple[str, ...]",
) -> "bool":
    """Validate `Host` and `Origin` headers on an inbound ACP WebSocket handshake.

    Enforces `allowed_hosts` when configured and applies fail-closed `Origin`
    checks: exact allowlist matching when `allowed_origins` is non-empty, or
    strict same-origin (scheme, host, and effective port) validation when
    `Origin` is present and no explicit allowlist is configured.
    """
    raw_host = (socket.headers.get("host") or "").strip().lower()
    parsed_host = _parse_host_header(raw_host)
    if not _validate_host_header(raw_host, parsed_host, allowed_hosts):
        return False
    return _validate_origin_header(
        socket.headers.get("origin"),
        parsed_host,
        allowed_origins,
        connection_scheme=socket.url.scheme,
    )


class WebSocketACPTransport:
    """`ACPTransport` adapter backed by a native Litestar `WebSocket` connection."""

    __slots__ = ("_closed", "_disconnect_notified", "_max_message_bytes", "_on_disconnect", "_socket")

    def __init__(
        self,
        socket: "WebSocket[Any, Any, Any]",
        *,
        max_message_bytes: "int" = 4 * 1024 * 1024,
        on_disconnect: "Callable[[], None] | None" = None,
    ) -> "None":
        """Initialize the WebSocket ACP transport wrapper.

        Args:
            socket: Accepted Litestar `WebSocket` connection.
            max_message_bytes: Maximum accepted inbound WebSocket frame size in bytes.
            on_disconnect: Optional callback invoked once when the inbound socket closes or disconnects.
        """
        self._socket = socket
        self._max_message_bytes = max_message_bytes
        self._on_disconnect = on_disconnect
        self._disconnect_notified = False
        self._closed = False

    async def receive_message(self) -> "bytes | str | None":
        """Receive one WebSocket frame, closing with `1009` if it exceeds `max_message_bytes`.

        Returns:
            Raw UTF-8 message bytes, or `None` when the socket disconnects or closes.
        """
        if self._closed:
            return None

        while True:
            try:
                event = await self._socket.receive()
            except WebSocketDisconnect:
                self._closed = True
                self._notify_disconnect()
                return None

            event_type = event.get("type")
            if event_type == "websocket.disconnect":
                self._closed = True
                self._notify_disconnect()
                return None

            if event_type != "websocket.receive":
                continue

            raw_bytes = event.get("bytes")
            raw_text = event.get("text")
            payload: bytes
            if isinstance(raw_bytes, (bytes, bytearray, memoryview)):
                payload = bytes(raw_bytes)
            elif raw_text is not None:
                payload = str(raw_text).encode("utf-8")
            else:
                continue

            if len(payload) > self._max_message_bytes:
                await self._close_with_code(
                    WS_1009_MESSAGE_TOO_BIG,
                    "Message exceeds maximum allowed size",
                )
                self._notify_disconnect()
                return None

            return payload

    async def send_message(self, payload: "bytes") -> "None":
        """Send one UTF-8 JSON-RPC text frame over the WebSocket.

        Args:
            payload: UTF-8 encoded JSON-RPC payload bytes.
        """
        if self._closed:
            return
        await self._socket.send_data(payload.decode("utf-8"), mode="text")

    async def close(self) -> "None":
        """Close the underlying WebSocket connection."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._socket.close()

    def _notify_disconnect(self) -> "None":
        if not self._disconnect_notified and self._on_disconnect is not None:
            self._disconnect_notified = True
            self._on_disconnect()

    async def _close_with_code(self, code: "int", reason: "str") -> "None":
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._socket.close(code=code, reason=reason)


def create_acp_websocket_handler(
    service: "ACPService",
    config: "ACPConfig",
) -> "WebsocketRouteHandler":
    """Build the native Litestar `@websocket` route handler for ACP.

    Merges `config.route_opt` and `config.auth` into the route `opt` mapping,
    attaches `config.guards`, validates `Host` and `Origin` headers before
    accepting the handshake, and runs an `ACPConnection` over
    `WebSocketACPTransport`.

    Args:
        service: Transport-agnostic `ACPService` handling ACP requests.
        config: `ACPConfig` governing path, security policies, guards, and limits.

    Returns:
        Configured Litestar `WebsocketRouteHandler` ready for route registration.
    """
    merged_opt: dict[str, Any] = dict(config.route_opt)
    if config.auth is not None:
        merged_opt["auth"] = config.auth

    guards = list(config.guards) if config.guards else None

    @websocket(path=config.path, guards=guards, opt=merged_opt or None)
    async def acp_websocket_handler(socket: "WebSocket[Any, Any, Any]") -> "None":
        """Handle one full-duplex ACP WebSocket session."""
        if not _validate_websocket_headers(
            socket,
            allowed_hosts=config.allowed_hosts,
            allowed_origins=config.allowed_origins,
        ):
            await socket.close(code=WS_1008_POLICY_VIOLATION, reason="Disallowed Origin or Host")
            return

        await socket.accept()
        tool_ctx = ToolContext.from_connection(socket)
        state = ACPConnectionState(
            owner=tool_ctx.owner_key() or ANONYMOUS_OWNER,
            context=tool_ctx,
        )
        transport = WebSocketACPTransport(
            socket,
            max_message_bytes=config.max_message_bytes,
            on_disconnect=state.cancel_all,
        )

        async def _on_request(method: "str", params: "dict[str, Any]", conn: "ACPConnection") -> "Any":
            return await service.handle_request(method, params, conn, state)

        async def _on_notification(method: "str", params: "dict[str, Any]", conn: "ACPConnection") -> "None":
            await service.handle_notification(method, params, conn, state)

        connection = ACPConnection(
            transport,
            on_request=_on_request,
            on_notification=_on_notification,
            max_message_bytes=config.max_message_bytes,
            max_pending_requests=config.max_pending_requests,
            request_timeout=config.client_rpc_timeout,
        )
        try:
            await connection.run()
        finally:
            state.cancel_all()
            await transport.close()

    return acp_websocket_handler


def _accepts_event_stream(accept_header: "str | None") -> "bool":
    """Return True when an HTTP `Accept` header explicitly includes `text/event-stream`."""
    if not accept_header:
        return False
    for raw_part in accept_header.split(","):
        media_type = raw_part.split(";", 1)[0].strip().lower()
        if media_type == "text/event-stream":
            return True
    return False


def _jsonrpc_response(
    payload: "dict[str, Any]",
    *,
    status_code: "int" = HTTP_200_OK,
    headers: "dict[str, str] | None" = None,
) -> "Response[bytes]":
    """Encode a JSON-RPC payload with centralized msgspec JSON serialization."""
    return Response(
        content=encode_json(payload),
        media_type="application/json",
        status_code=status_code,
        headers=headers,
    )


def _jsonrpc_error(
    request_id: "int | str | None",
    code: "int",
    message: "str",
    *,
    data: "Any" = None,
    status_code: "int" = HTTP_400_BAD_REQUEST,
    headers: "dict[str, str] | None" = None,
) -> "Response[bytes]":
    """Construct a JSON-RPC 2.0 error HTTP response."""
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return _jsonrpc_response(
        {"jsonrpc": "2.0", "id": request_id, "error": error_obj},
        status_code=status_code,
        headers=headers,
    )


def _validate_http_headers(request: "Request[Any, Any, Any]", config: "ACPConfig") -> "Response[bytes] | None":
    """Validate `Host` and `Origin` headers on an inbound ACP HTTP request."""
    raw_host = (request.headers.get("host") or "").strip().lower()
    parsed_host = _parse_host_header(raw_host)
    if not _validate_host_header(raw_host, parsed_host, config.allowed_hosts):
        return _jsonrpc_error(None, INVALID_PARAMS, "Host not allowed", status_code=HTTP_403_FORBIDDEN)
    if not _validate_origin_header(
        request.headers.get("origin"),
        parsed_host,
        config.allowed_origins,
        connection_scheme=request.url.scheme,
    ):
        return _jsonrpc_error(None, INVALID_PARAMS, "Origin not allowed", status_code=HTTP_403_FORBIDDEN)
    return None


def _extract_session_id(result: "Any") -> "str | None":
    """Extract `sessionId` or `session_id` from a `session/new` result payload."""
    if isinstance(result, SessionNewResult):
        return result.session_id or None
    if isinstance(result, dict):
        raw = result.get("sessionId") or result.get("session_id")
        return raw if isinstance(raw, str) and raw else None
    return None


def _resolve_owner_context(request: "Request[Any, Any, Any]") -> "tuple[ToolContext, str]":
    """Build `ToolContext` and owner key from an HTTP request."""
    tool_ctx = ToolContext.from_connection(request)
    return tool_ctx, tool_ctx.owner_key() or ANONYMOUS_OWNER


async def _parse_http_jsonrpc_body(
    request: "Request[Any, Any, Any]",
    config: "ACPConfig",
) -> "tuple[dict[str, Any] | None, Response[bytes] | None]":
    """Validate Content-Type, body size, and JSON-RPC 2.0 object framing for `POST /acp`."""
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return None, _jsonrpc_error(
            None,
            INVALID_REQUEST,
            "Content-Type must be application/json",
            status_code=HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        )

    raw_length = request.headers.get("content-length")
    too_large = False
    if raw_length is not None:
        with contextlib.suppress(ValueError):
            too_large = int(raw_length) > config.max_message_bytes

    body = b"" if too_large else await request.body()
    if too_large or len(body) > config.max_message_bytes:
        return None, _jsonrpc_error(
            None,
            INVALID_REQUEST,
            "Message exceeds maximum allowed size",
            status_code=HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

    try:
        payload = decode_json(body)
    except (SerializationException, msgspec.DecodeError, ValueError):
        return None, _jsonrpc_error(None, PARSE_ERROR, "Invalid JSON payload", status_code=HTTP_400_BAD_REQUEST)

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        msg = (
            "JSON-RPC batch arrays and non-object payloads are not supported"
            if not isinstance(payload, dict)
            else "Invalid JSON-RPC version"
        )
        return None, _jsonrpc_error(None, INVALID_REQUEST, msg, status_code=HTTP_400_BAD_REQUEST)

    return payload, None


def _validate_method_message(
    payload: "dict[str, Any]",
) -> "tuple[str, int | str | None, dict[str, Any], Response[bytes] | None]":
    """Validate a JSON-RPC 2.0 request or notification payload containing `method`."""
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return "", None, {}, _jsonrpc_error(None, INVALID_REQUEST, "Invalid JSON-RPC method")

    has_id = "id" in payload
    req_id: int | str | None = None
    if has_id:
        raw_id = payload["id"]
        if not _is_valid_request_id(raw_id):
            return (
                "",
                None,
                {},
                _jsonrpc_error(
                    None,
                    INVALID_REQUEST,
                    "JSON-RPC request id must be a non-null string or integer",
                ),
            )
        req_id = raw_id

    params = payload.get("params")
    if params is None:
        params_dict: dict[str, Any] = {}
    elif isinstance(params, dict):
        params_dict = params
    else:
        return "", req_id, {}, _jsonrpc_error(req_id, INVALID_PARAMS, "JSON-RPC params must be an object")

    return ("request" if has_id else "notification"), req_id, params_dict, None


def _validate_rpc_message(
    payload: "dict[str, Any]",
) -> "tuple[str, int | str | None, dict[str, Any], Response[bytes] | None]":
    """Classify and validate a decoded JSON-RPC 2.0 dictionary payload."""
    if "method" in payload:
        return _validate_method_message(payload)

    if "id" in payload and ("result" in payload or "error" in payload):
        raw_id = payload["id"]
        if not _is_valid_request_id(raw_id):
            return (
                "",
                None,
                {},
                _jsonrpc_error(
                    None,
                    INVALID_REQUEST,
                    "JSON-RPC response id must be a non-null string or integer",
                ),
            )
        return "response", raw_id, {}, None

    return "", None, {}, _jsonrpc_error(None, INVALID_REQUEST, "Malformed JSON-RPC message")


class _PromptStreamPeer:
    """`ACPPeer` adapter forwarding `session/update` notifications to an inline POST SSE stream."""

    __slots__ = ("_send_stream", "send_request")

    def __init__(
        self,
        conn: "ACPHTTPConnection",
        send_stream: "MemoryObjectSendStream[dict[str, Any]]",
    ) -> "None":
        self._send_stream = send_stream
        self.send_request = conn.send_request

    async def send_notification(self, method: "str", params: "Any" = None) -> "None":
        """Forward a JSON-RPC notification frame to the inline SSE stream."""
        frame: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            frame["params"] = decode_json(encode_json(params))
        await self._send_stream.send(frame)


def _stream_prompt_response(
    request: "Request[Any, Any, Any]",
    service: "ACPService",
    config: "ACPConfig",
    conn: "ACPHTTPConnection",
    req_id: "int | str",
    params: "dict[str, Any]",
) -> "ServerSentEvent":
    """Stream `session/prompt` updates and final JSON-RPC response over SSE."""

    async def _produce(send_stream: "MemoryObjectSendStream[dict[str, Any]]") -> "dict[str, Any]":
        peer = _PromptStreamPeer(conn, send_stream)
        try:
            result = await service.handle_request("session/prompt", params, peer, conn.state)
        except ACPError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": exc.to_dict()}
        except Exception:
            _logger.exception("Unhandled error streaming ACP HTTP session/prompt")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": INTERNAL_ERROR, "message": "Internal agent error"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    owner = start_stream(
        request.scope,
        _produce,
        capacity=DEFAULT_HTTP_QUEUE_CAPACITY,
        cleanup_timeout=config.stream_cleanup_timeout,
    )

    async def _event_stream() -> "AsyncGenerator[ServerSentEventMessage, None]":
        try:
            async for frame in owner.receiver:
                yield ServerSentEventMessage(data=encode_json(frame).decode("utf-8"), event="message")
            final_payload = await owner.result()
            yield ServerSentEventMessage(data=encode_json(final_payload).decode("utf-8"), event="message")
        finally:
            await owner.close()

    response = ServerSentEvent(_event_stream())
    response.headers[ACP_CONNECTION_ID_HEADER] = conn.connection_id
    response.headers["X-Accel-Buffering"] = "no"
    return response


async def _handle_http_initialize(
    service: "ACPService",
    connection_manager: "ACPHTTPConnectionManager",
    *,
    owner_id: "str",
    tool_ctx: "ToolContext",
    req_id: "int | str",
    params: "dict[str, Any]",
) -> "Response[bytes]":
    """Create an `ACPHTTPConnection` and complete the ACP `initialize` handshake."""
    try:
        conn = await connection_manager.create_connection(
            owner_id=owner_id,
            state=ACPConnectionState(owner=owner_id, context=tool_ctx),
        )
    except StreamLimitExceeded as exc:
        return _jsonrpc_error(req_id, INTERNAL_ERROR, str(exc), status_code=HTTP_503_SERVICE_UNAVAILABLE)

    initialized = False
    try:
        result = await service.handle_request("initialize", params, conn, conn.state)
        initialized = True
    except ACPError as exc:
        return _jsonrpc_error(req_id, exc.code, exc.message, data=exc.data, status_code=HTTP_200_OK)
    finally:
        if not initialized:
            await connection_manager.close_connection(conn.connection_id, owner_id=owner_id)

    return _jsonrpc_response(
        {"jsonrpc": "2.0", "id": req_id, "result": result},
        status_code=HTTP_200_OK,
        headers={ACP_CONNECTION_ID_HEADER: conn.connection_id},
    )


async def _dispatch_http_rpc_request(
    request: "Request[Any, Any, Any]",
    service: "ACPService",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
    *,
    conn: "ACPHTTPConnection",
    owner_id: "str",
    method: "str",
    req_id: "int | str",
    params: "dict[str, Any]",
) -> "Response[Any]":
    """Execute a non-initialize ACP JSON-RPC request over Streamable HTTP."""
    if method == "session/prompt" and _accepts_event_stream(request.headers.get("accept")):
        return _stream_prompt_response(request, service, config, conn, req_id, params)

    headers: dict[str, str] = {ACP_CONNECTION_ID_HEADER: conn.connection_id}
    try:
        result = await service.handle_request(method, params, conn, conn.state)
    except ACPError as exc:
        return _jsonrpc_error(req_id, exc.code, exc.message, data=exc.data, status_code=HTTP_200_OK, headers=headers)
    except Exception:
        _logger.exception("Unhandled error handling ACP HTTP request %r", method)
        return _jsonrpc_error(
            req_id,
            INTERNAL_ERROR,
            "Internal agent error",
            status_code=HTTP_200_OK,
            headers=headers,
        )

    if method == "session/new":
        session_id = _extract_session_id(result)
        if session_id is not None:
            await connection_manager.bind_session(conn.connection_id, session_id, owner_id=owner_id)
            headers[ACP_SESSION_ID_HEADER] = session_id

    return _jsonrpc_response(
        {"jsonrpc": "2.0", "id": req_id, "result": result}, status_code=HTTP_200_OK, headers=headers
    )


async def _resolve_http_connection(
    request: "Request[Any, Any, Any]",
    connection_manager: "ACPHTTPConnectionManager",
    *,
    owner_id: "str",
    req_id: "int | str | None" = None,
) -> "tuple[ACPHTTPConnection | None, Response[bytes] | None]":
    """Extract `Acp-Connection-Id` and look up the active owner-bound HTTP connection."""
    raw_conn_id = (request.headers.get(ACP_CONNECTION_ID_HEADER) or "").strip()
    if not raw_conn_id:
        return None, _jsonrpc_error(
            req_id,
            INVALID_REQUEST,
            f"Missing {ACP_CONNECTION_ID_HEADER} header",
            status_code=HTTP_400_BAD_REQUEST,
        )
    conn = await connection_manager.get_connection(raw_conn_id, owner_id=owner_id)
    if conn is None:
        return None, _jsonrpc_error(
            req_id,
            ACP_RESOURCE_NOT_FOUND,
            "ACP HTTP connection not found",
            status_code=HTTP_404_NOT_FOUND,
        )
    return conn, None


async def _dispatch_connected_post(
    request: "Request[Any, Any, Any]",
    service: "ACPService",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
    *,
    payload: "dict[str, Any]",
    kind: "str",
    req_id: "int | str | None",
    params_dict: "dict[str, Any]",
    owner_id: "str",
    tool_ctx: "ToolContext",
) -> "Response[Any]":
    """Dispatch a non-initialize `POST` payload bound to an active `Acp-Connection-Id`."""
    conn, conn_error = await _resolve_http_connection(request, connection_manager, owner_id=owner_id, req_id=req_id)
    if conn_error is not None or conn is None:
        return conn_error or _jsonrpc_error(
            req_id, ACP_RESOURCE_NOT_FOUND, "ACP HTTP connection not found", status_code=HTTP_404_NOT_FOUND
        )
    conn.state.context = tool_ctx

    if kind == "response":
        conn.resolve_response(payload)
        return Response(content=b"", status_code=HTTP_202_ACCEPTED)
    if kind == "notification":
        await service.handle_notification(payload["method"], params_dict, conn, conn.state)
        return Response(content=b"", status_code=HTTP_202_ACCEPTED)
    if req_id is None:
        return _jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC request id is required")

    return await _dispatch_http_rpc_request(
        request,
        service,
        config,
        connection_manager,
        conn=conn,
        owner_id=owner_id,
        method=payload["method"],
        req_id=req_id,
        params=params_dict,
    )


async def _handle_http_post(
    request: "Request[Any, Any, Any]",
    service: "ACPService",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
) -> "Response[Any]":
    """Handle `POST` ACP Streamable HTTP requests, notifications, and client responses."""
    header_error = _validate_http_headers(request, config)
    if header_error is not None:
        return header_error

    payload, body_error = await _parse_http_jsonrpc_body(request, config)
    if body_error is not None or payload is None:
        return body_error or _jsonrpc_error(None, INVALID_REQUEST, "Invalid JSON-RPC payload")

    kind, req_id, params_dict, msg_error = _validate_rpc_message(payload)
    if msg_error is not None:
        return msg_error

    tool_ctx, owner_id = _resolve_owner_context(request)
    if kind == "request" and payload["method"] == "initialize" and req_id is not None:
        return await _handle_http_initialize(
            service,
            connection_manager,
            owner_id=owner_id,
            tool_ctx=tool_ctx,
            req_id=req_id,
            params=params_dict,
        )

    return await _dispatch_connected_post(
        request,
        service,
        config,
        connection_manager,
        payload=payload,
        kind=kind,
        req_id=req_id,
        params_dict=params_dict,
        owner_id=owner_id,
        tool_ctx=tool_ctx,
    )


async def _handle_http_get(
    request: "Request[Any, Any, Any]",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
) -> "Response[Any]":
    """Handle `GET` ACP Streamable HTTP SSE stream subscription requests."""
    header_error = _validate_http_headers(request, config)
    if header_error is not None:
        return header_error

    if not _accepts_event_stream(request.headers.get("accept")):
        return _jsonrpc_error(
            None,
            INVALID_REQUEST,
            "Accept header must include text/event-stream",
            status_code=HTTP_406_NOT_ACCEPTABLE,
        )

    raw_conn_id = (request.headers.get(ACP_CONNECTION_ID_HEADER) or "").strip()
    if not raw_conn_id:
        return _jsonrpc_error(
            None,
            INVALID_REQUEST,
            f"Missing {ACP_CONNECTION_ID_HEADER} header",
            status_code=HTTP_400_BAD_REQUEST,
        )

    _, owner_id = _resolve_owner_context(request)
    try:
        _, stream = await connection_manager.open_sse_stream(raw_conn_id, owner_id=owner_id)
    except ACPError as exc:
        return _jsonrpc_error(None, exc.code, exc.message, status_code=HTTP_404_NOT_FOUND)
    except StreamLimitExceeded as exc:
        return _jsonrpc_error(None, INTERNAL_ERROR, str(exc), status_code=HTTP_503_SERVICE_UNAVAILABLE)

    async def _produce(send_stream: "MemoryObjectSendStream[dict[str, Any]]") -> "None":
        try:
            async for frame in stream:
                await send_stream.send(frame)
        finally:
            await stream.aclose()

    owner = start_stream(
        request.scope,
        _produce,
        capacity=DEFAULT_HTTP_QUEUE_CAPACITY,
        cleanup_timeout=config.stream_cleanup_timeout,
    )

    async def _event_stream() -> "AsyncGenerator[ServerSentEventMessage, None]":
        try:
            async for frame in owner.receiver:
                yield ServerSentEventMessage(data=encode_json(frame).decode("utf-8"), event="message")
        finally:
            await owner.close()

    response = ServerSentEvent(_event_stream())
    response.headers[ACP_CONNECTION_ID_HEADER] = raw_conn_id
    response.headers["X-Accel-Buffering"] = "no"
    return response


async def _handle_http_delete(
    request: "Request[Any, Any, Any]",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
) -> "Response[Any]":
    """Handle `DELETE` ACP Streamable HTTP connection close requests."""
    header_error = _validate_http_headers(request, config)
    if header_error is not None:
        return header_error

    raw_conn_id = (request.headers.get(ACP_CONNECTION_ID_HEADER) or "").strip()
    if not raw_conn_id:
        return _jsonrpc_error(
            None,
            INVALID_REQUEST,
            f"Missing {ACP_CONNECTION_ID_HEADER} header",
            status_code=HTTP_400_BAD_REQUEST,
        )

    _, owner_id = _resolve_owner_context(request)
    closed = await connection_manager.close_connection(raw_conn_id, owner_id=owner_id)
    if not closed:
        return _jsonrpc_error(
            None,
            ACP_RESOURCE_NOT_FOUND,
            "ACP HTTP connection not found",
            status_code=HTTP_404_NOT_FOUND,
        )
    return Response(content=b"", status_code=HTTP_204_NO_CONTENT)


def create_acp_http_controller(
    service: "ACPService",
    config: "ACPConfig",
    connection_manager: "ACPHTTPConnectionManager",
) -> "type[Controller]":
    """Build the opt-in Litestar Streamable HTTP `Controller` for ACP.

    Mounts `POST`, `GET` SSE, and `DELETE` on `config.path` with `config.guards`,
    merged `config.route_opt` / `config.auth`, `config.include_in_schema`,
    `Host`/`Origin` validation, `max_message_bytes` enforcement, and
    `StreamCleanupMiddleware` teardown.

    Args:
        service: Transport-agnostic `ACPService` handling ACP requests.
        config: `ACPConfig` governing path, security policies, guards, and limits.
        connection_manager: `ACPHTTPConnectionManager` owning HTTP connection state.

    Returns:
        Configured Litestar `Controller` subclass ready for route registration.
    """
    merged_opt: dict[str, Any] = dict(config.route_opt)
    if config.auth is not None:
        merged_opt["auth"] = config.auth

    route_guards = list(config.guards) if config.guards else None
    route_opt = merged_opt or None

    class ACPHTTPController(Controller):
        """Opt-in Streamable HTTP RFD controller for Agent Client Protocol (ACP)."""

        path = config.path
        guards = route_guards
        opt = route_opt
        include_in_schema = config.include_in_schema
        middleware = [StreamCleanupMiddleware()]

        @post("/", status_code=HTTP_200_OK)
        async def handle_post(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
            """Handle inbound ACP JSON-RPC requests, notifications, and client responses."""
            return await _handle_http_post(request, service, config, connection_manager)

        @get("/", status_code=HTTP_200_OK)
        async def handle_get(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
            """Open a server-initiated SSE stream for an owner-bound ACP HTTP connection."""
            return await _handle_http_get(request, config, connection_manager)

        @delete("/", status_code=HTTP_200_OK)
        async def handle_delete(self, request: "Request[Any, Any, Any]") -> "Response[Any]":
            """Close an owner-bound ACP HTTP connection and wake any active SSE streams."""
            return await _handle_http_delete(request, config, connection_manager)

    return ACPHTTPController

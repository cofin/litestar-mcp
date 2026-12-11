# ruff: noqa: ASYNC109
"""Bidirectional JSON-RPC 2.0 connection framing for Agent Client Protocol (ACP)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeGuard

import anyio
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.acp.models import ACP_REQUEST_CANCELLED, ACPError
from litestar_mcp.core.jsonrpc import (
    _MAX_METHOD_REFLECTION_LEN,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
)
from litestar_mcp.core.serialization import decode_json, encode_json

__all__ = (
    "ACPConnection",
    "ACPPeer",
    "ACPTransport",
    "NotificationHandler",
    "RequestHandler",
)

_logger = logging.getLogger(__name__)


class ACPTransport(Protocol):
    """Abstract full-duplex message transport for `ACPConnection`."""

    async def receive_message(self) -> "bytes | str | None":
        """Receive one raw JSON-RPC message, or `None` on clean EOF or close."""
        ...

    async def send_message(self, payload: "bytes") -> "None":
        """Send one UTF-8 JSON-RPC message frame."""
        ...

    async def close(self) -> "None":
        """Close the underlying transport."""
        ...


class ACPPeer(Protocol):
    """Protocol for outbound JSON-RPC notifications and requests consumed by `ACPService`."""

    async def send_notification(self, method: "str", params: "Any" = None) -> "None":
        """Send an outbound JSON-RPC 2.0 notification."""
        ...

    async def send_request(
        self,
        method: "str",
        params: "Any" = None,
        *,
        timeout: "float | None" = None,
    ) -> "Any":
        """Send an outbound JSON-RPC 2.0 request and await the correlated response."""
        ...


RequestHandler = Callable[[str, dict[str, Any], "ACPConnection"], Awaitable[Any]]
"""Async handler signature for inbound JSON-RPC 2.0 requests."""

NotificationHandler = Callable[[str, dict[str, Any], "ACPConnection"], Awaitable[None]]
"""Async handler signature for inbound JSON-RPC 2.0 notifications."""


@dataclass(slots=True)
class _PendingRequest:
    """In-flight outbound JSON-RPC request awaiting a peer response."""

    event: "anyio.Event"
    """Event signaled when a response or cancellation arrives."""
    result: "Any" = None
    """Decoded JSON-RPC result value when the peer succeeds."""
    error: "ACPError | None" = None
    """Structured ACP error when the peer fails or the connection closes."""


def _is_valid_request_id(value: "Any") -> "TypeGuard[int | str]":
    """Return True when value is a valid non-null, non-boolean JSON-RPC 2.0 id."""
    return isinstance(value, (int, str)) and not isinstance(value, bool)


class ACPConnection:
    """Bidirectional JSON-RPC 2.0 connection supporting concurrent requests and callbacks."""

    __slots__ = (
        "_active_inbound_requests",
        "_closed",
        "_inbound_closed",
        "_max_concurrent_requests",
        "_max_message_bytes",
        "_max_pending_requests",
        "_next_request_id",
        "_on_notification",
        "_on_request",
        "_pending",
        "_request_timeout",
        "_send_lock",
        "_task_group",
        "_transport",
    )

    def __init__(
        self,
        transport: "ACPTransport",
        *,
        on_request: "RequestHandler | None" = None,
        on_notification: "NotificationHandler | None" = None,
        max_message_bytes: "int" = 4 * 1024 * 1024,
        max_pending_requests: "int" = 64,
        max_concurrent_requests: "int" = 64,
        request_timeout: "float" = 60.0,
    ) -> "None":
        """Initialize a bidirectional ACP JSON-RPC 2.0 connection.

        Args:
            transport: Underlying full-duplex message transport.
            on_request: Optional async handler for inbound JSON-RPC requests.
            on_notification: Optional async handler for inbound JSON-RPC notifications.
            max_message_bytes: Maximum accepted inbound message size in bytes.
            max_pending_requests: Maximum concurrent outbound requests awaiting responses.
            max_concurrent_requests: Maximum concurrent inbound request handlers in flight.
            request_timeout: Default timeout in seconds for outbound `send_request` calls.
        """
        self._transport = transport
        self._on_request = on_request
        self._on_notification = on_notification
        self._max_message_bytes = max_message_bytes
        self._max_pending_requests = max_pending_requests
        self._max_concurrent_requests = max_concurrent_requests
        self._request_timeout = request_timeout
        self._send_lock = anyio.Lock()
        self._pending: dict[int | str, _PendingRequest] = {}
        self._active_inbound_requests = 0
        self._next_request_id = 0
        self._closed = False
        self._inbound_closed = False
        self._task_group: anyio.abc.TaskGroup | None = None

    @property
    def pending_count(self) -> "int":
        """Number of currently in-flight outbound JSON-RPC requests."""
        return len(self._pending)

    @property
    def is_running(self) -> "bool":
        """Whether `run()` is currently active on this connection."""
        return self._task_group is not None

    def set_handlers(
        self,
        *,
        on_request: "RequestHandler | None" = None,
        on_notification: "NotificationHandler | None" = None,
    ) -> "None":
        """Attach or replace the inbound request and notification handlers.

        Args:
            on_request: Async handler invoked for inbound JSON-RPC requests.
            on_notification: Async handler invoked for inbound JSON-RPC notifications.
        """
        self._on_request = on_request
        self._on_notification = on_notification

    async def send_notification(self, method: "str", params: "Any" = None) -> "None":
        """Send an outbound JSON-RPC 2.0 notification.

        Args:
            method: JSON-RPC method name.
            params: Optional notification parameters payload.

        Raises:
            ACPError: If the connection is already closed.
        """
        if self._closed:
            raise ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed")
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send_payload(payload)

    async def send_request(
        self,
        method: "str",
        params: "Any" = None,
        *,
        timeout: "float | None" = None,
    ) -> "Any":
        """Send an outbound JSON-RPC 2.0 request and await the correlated response.

        Args:
            method: JSON-RPC method name.
            params: Optional request parameters payload.
            timeout: Optional per-call timeout override in seconds.

        Returns:
            The decoded JSON-RPC `result` value returned by the peer.

        Raises:
            ACPError: If the connection is closed, the pending request cap is exceeded,
                or the peer returns a JSON-RPC error object.
            TimeoutError: If no response arrives before the timeout expires.
        """
        if self._closed or self._inbound_closed:
            raise ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed")
        if len(self._pending) >= self._max_pending_requests:
            raise ACPError(INTERNAL_ERROR, "Too many pending outbound ACP requests")

        self._next_request_id += 1
        req_id = f"srv-{self._next_request_id}"
        pending = _PendingRequest(event=anyio.Event())
        self._pending[req_id] = pending

        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        effective_timeout = self._request_timeout if timeout is None else timeout
        try:
            await self._send_payload(payload)
            with anyio.fail_after(effective_timeout):
                await pending.event.wait()
        finally:
            self._pending.pop(req_id, None)

        if pending.error is not None:
            raise pending.error
        return pending.result

    async def run(self) -> "None":
        """Read and dispatch JSON-RPC 2.0 messages until the transport reaches EOF or closes."""
        try:
            async with anyio.create_task_group() as task_group:
                self._task_group = task_group
                try:
                    while not self._closed:
                        raw = await self._transport.receive_message()
                        if raw is None:
                            break
                        await self._dispatch_raw(raw, task_group)
                finally:
                    self._inbound_closed = True
                    self._fail_pending(ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed"))
        finally:
            self._task_group = None
            self._inbound_closed = True
            self._fail_pending(ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed"))

    async def close(self) -> "None":
        """Close the connection, fail all pending outbound requests, and close the transport."""
        self._closed = True
        self._inbound_closed = True
        self._fail_pending(ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed"))
        if self._task_group is not None:
            self._task_group.cancel_scope.cancel()
        await self._transport.close()

    async def _send_payload(self, payload: "dict[str, Any]") -> "None":
        encoded = encode_json(payload)
        async with self._send_lock:
            await self._transport.send_message(encoded)

    async def _send_error(
        self,
        msg_id: "int | str | None",
        code: "int",
        message: "str",
        data: "Any | None" = None,
    ) -> "None":
        error_obj: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error_obj["data"] = data
        await self._send_payload({"jsonrpc": "2.0", "id": msg_id, "error": error_obj})

    def _fail_pending(self, error: "ACPError") -> "None":
        for pending in tuple(self._pending.values()):
            if pending.error is None:
                pending.error = error
            pending.event.set()

    async def _dispatch_raw(self, raw: "bytes | str", task_group: "anyio.abc.TaskGroup") -> "None":
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(raw_bytes) > self._max_message_bytes:
            await self._send_error(None, INVALID_REQUEST, "Message exceeds maximum allowed size")
            return

        try:
            payload = decode_json(raw_bytes)
        except (SerializationException, msgspec.DecodeError, ValueError):
            await self._send_error(None, PARSE_ERROR, "Parse error")
            return

        if not isinstance(payload, dict):
            await self._send_error(None, INVALID_REQUEST, "Request must be a JSON object")
            return

        if payload.get("jsonrpc") != "2.0":
            raw_id = payload.get("id")
            err_id = raw_id if _is_valid_request_id(raw_id) else None
            await self._send_error(err_id, INVALID_REQUEST, "Invalid JSON-RPC version; expected '2.0'")
            return

        if "method" in payload:
            await self._dispatch_method(payload, task_group)
            return

        if "result" in payload or "error" in payload:
            self._handle_response(payload)
            return

        await self._send_error(None, INVALID_REQUEST, "Invalid JSON-RPC message")

    async def _dispatch_method(self, payload: "dict[str, Any]", task_group: "anyio.abc.TaskGroup") -> "None":
        has_id = "id" in payload
        raw_id = payload.get("id")
        if has_id:
            if not _is_valid_request_id(raw_id):
                await self._send_error(None, INVALID_REQUEST, "Request id must be a non-null string or integer")
                return
            req_id: int | str | None = raw_id
        else:
            req_id = None

        method = payload.get("method")
        if not isinstance(method, str) or not method:
            await self._send_error(req_id, INVALID_REQUEST, "Missing or invalid method")
            return

        raw_params = payload.get("params")
        if "params" in payload and raw_params is not None and not isinstance(raw_params, dict):
            if req_id is not None:
                await self._send_error(req_id, INVALID_PARAMS, "Request params must be a JSON object")
            return

        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if req_id is not None:
            if self._active_inbound_requests >= self._max_concurrent_requests:
                await self._send_error(req_id, INTERNAL_ERROR, "Too many concurrent inbound ACP requests")
                return
            self._active_inbound_requests += 1
            task_group.start_soon(self._handle_request, req_id, method, params)
        else:
            task_group.start_soon(self._handle_notification, method, params)

    def _handle_response(self, payload: "dict[str, Any]") -> "None":
        raw_id = payload.get("id")
        if not _is_valid_request_id(raw_id):
            _logger.debug("Ignoring ACP response with invalid id: %r", raw_id)
            return
        pending = self._pending.get(raw_id)
        if pending is None:
            _logger.debug("Ignoring ACP response for unknown request id: %r", raw_id)
            return
        if "error" in payload and payload["error"] is not None:
            raw_error = payload["error"]
            if isinstance(raw_error, dict):
                raw_code = raw_error.get("code", INTERNAL_ERROR)
                code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else INTERNAL_ERROR
                message = str(raw_error.get("message", "ACP error"))
                data = raw_error.get("data")
                pending.error = ACPError(code=code, message=message, data=data)
            else:
                pending.error = ACPError(code=INTERNAL_ERROR, message="Malformed JSON-RPC error response")
        else:
            pending.result = payload.get("result")
        pending.event.set()

    async def _handle_request(self, req_id: "int | str", method: "str", params: "dict[str, Any]") -> "None":
        try:
            if self._on_request is None:
                reflected = method[:_MAX_METHOD_REFLECTION_LEN]
                await self._send_response_safe(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": METHOD_NOT_FOUND, "message": f"Method not found: {reflected}"},
                    }
                )
                return

            try:
                result = await self._on_request(method, params, self)
            except ACPError as exc:
                await self._send_response_safe({"jsonrpc": "2.0", "id": req_id, "error": exc.to_dict()})
            except Exception:
                _logger.exception("ACP request handler %r raised", method)
                await self._send_response_safe(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": INTERNAL_ERROR, "message": "Internal error"},
                    }
                )
            else:
                await self._send_response_safe({"jsonrpc": "2.0", "id": req_id, "result": result})
        finally:
            self._active_inbound_requests -= 1

    async def _handle_notification(self, method: "str", params: "dict[str, Any]") -> "None":
        if self._on_notification is None:
            return
        try:
            await self._on_notification(method, params, self)
        except Exception:
            _logger.exception("ACP notification handler %r raised", method)

    async def _send_response_safe(self, payload: "dict[str, Any]") -> "None":
        if self._closed:
            return
        try:
            await self._send_payload(payload)
        except Exception:
            if self._inbound_closed or self._closed:
                _logger.debug("Suppressing ACP response send failure after close")
                return
            _logger.exception("Failed to send ACP response payload")

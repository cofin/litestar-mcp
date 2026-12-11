"""Stateful Streamable HTTP connection manager and SSE delivery for ACP."""

import asyncio
import contextlib
import logging
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from litestar_mcp.acp.connection import _is_valid_request_id
from litestar_mcp.acp.models import ACP_REQUEST_CANCELLED, ACP_RESOURCE_NOT_FOUND, ACPError
from litestar_mcp.acp.service import ACPConnectionState
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.sse import StreamLimitExceeded

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

__all__ = (
    "ACP_CONNECTION_ID_HEADER",
    "ACP_SESSION_ID_HEADER",
    "DEFAULT_HTTP_CONNECTION_TTL_SECONDS",
    "DEFAULT_HTTP_MAX_CONNECTIONS",
    "DEFAULT_HTTP_MAX_PENDING_RPC",
    "DEFAULT_HTTP_MAX_STREAMS_PER_CONNECTION",
    "DEFAULT_HTTP_QUEUE_CAPACITY",
    "DEFAULT_HTTP_RPC_TIMEOUT_SECONDS",
    "ACPHTTPConnection",
    "ACPHTTPConnectionManager",
)

ACP_CONNECTION_ID_HEADER: str = "Acp-Connection-Id"
"""HTTP header carrying the server-assigned ACP Streamable HTTP connection identifier."""

ACP_SESSION_ID_HEADER: str = "Acp-Session-Id"
"""HTTP header carrying an ACP session identifier returned on `session/new`."""

DEFAULT_HTTP_CONNECTION_TTL_SECONDS: int = 1800
"""Default idle TTL in seconds before an ACP Streamable HTTP connection is evicted."""

DEFAULT_HTTP_MAX_CONNECTIONS: int = 1024
"""Default maximum number of concurrent ACP Streamable HTTP connections."""

DEFAULT_HTTP_QUEUE_CAPACITY: int = 256
"""Default bounded queue size per ACP Streamable HTTP SSE consumer stream."""

DEFAULT_HTTP_MAX_PENDING_RPC: int = 64
"""Default maximum concurrent outbound server-to-client JSON-RPC requests per connection."""

DEFAULT_HTTP_MAX_STREAMS_PER_CONNECTION: int = 8
"""Default maximum concurrent SSE streams per ACP Streamable HTTP connection."""

DEFAULT_HTTP_RPC_TIMEOUT_SECONDS: float = 60.0
"""Default timeout in seconds for correlated outbound server-to-client JSON-RPC requests."""

_CLOSED = object()
_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _SSEStream:
    """Bounded per-consumer SSE queue bound to an ACP Streamable HTTP connection."""

    stream_id: "str"
    """Unique identifier for this SSE stream."""
    connection_id: "str"
    """Identifier of the owning ACP HTTP connection."""
    queue: "asyncio.Queue[dict[str, Any] | object]"
    """Bounded outbound JSON-RPC frame queue."""
    active: "bool" = False
    """Whether a consumer is actively iterating this stream."""
    closed: "bool" = False
    """Whether this stream has been closed."""


class ACPHTTPConnection:
    """Stateful Streamable HTTP ACP connection satisfying `ACPPeer`.

    Preserves negotiated `ACPConnectionState` across separate HTTP requests,
    publishes notifications and outbound server-to-client JSON-RPC requests
    to active SSE streams, and correlates client responses by request ID.
    """

    __slots__ = (
        "_max_pending_rpc",
        "_next_request_id",
        "_publisher",
        "_rpc_timeout_seconds",
        "closed",
        "connection_id",
        "last_seen_at",
        "owner_id",
        "pending_rpc",
        "state",
    )

    def __init__(
        self,
        *,
        connection_id: "str",
        owner_id: "str",
        state: "ACPConnectionState",
        last_seen_at: "float",
        publisher: "Callable[[str, dict[str, Any]], Awaitable[None]]",
        max_pending_rpc: "int" = DEFAULT_HTTP_MAX_PENDING_RPC,
        rpc_timeout_seconds: "float" = DEFAULT_HTTP_RPC_TIMEOUT_SECONDS,
    ) -> "None":
        """Initialize an ACP Streamable HTTP connection.

        Args:
            connection_id: Server-assigned `Acp-Connection-Id` value.
            owner_id: Principal owner key scoping access to this connection.
            state: Per-connection negotiated ACP state preserved across requests.
            last_seen_at: Monotonic timestamp of the latest activity in seconds.
            publisher: Async callback delivering JSON-RPC frames to SSE streams.
            max_pending_rpc: Maximum concurrent in-flight outbound JSON-RPC requests.
            rpc_timeout_seconds: Default timeout in seconds for outbound requests.
        """
        self.connection_id: str = connection_id
        self.owner_id: str = owner_id
        self.state: ACPConnectionState = state
        self.last_seen_at: float = last_seen_at
        self.closed: bool = False
        self.pending_rpc: dict[int | str, asyncio.Future[Any]] = {}
        self._publisher = publisher
        self._max_pending_rpc = max_pending_rpc
        self._rpc_timeout_seconds = rpc_timeout_seconds
        self._next_request_id = 0

    async def send_notification(self, method: "str", params: "Any" = None) -> "None":
        """Publish an outbound JSON-RPC 2.0 notification to bound SSE streams.

        Args:
            method: JSON-RPC notification method name.
            params: Optional notification parameters payload.

        Raises:
            ACPError: If the connection has already been closed.
        """
        if self.closed:
            raise ACPError(ACP_REQUEST_CANCELLED, "ACP HTTP connection closed")
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = self._normalize_params(params)
        await self._publisher(self.connection_id, payload)

    async def send_request(
        self,
        method: "str",
        params: "Any" = None,
        *,
        timeout: "float | None" = None,
    ) -> "Any":
        """Publish an outbound JSON-RPC 2.0 request and await the client response.

        Args:
            method: JSON-RPC request method name.
            params: Optional request parameters payload.
            timeout: Optional per-call timeout override in seconds.

        Returns:
            The JSON-RPC `result` value returned by the client.

        Raises:
            ACPError: If the connection is closed, `max_pending_rpc` concurrent requests
                are already in flight, or the client responds with an error.
            TimeoutError: If no response arrives before the timeout expires.
        """
        if self.closed:
            raise ACPError(ACP_REQUEST_CANCELLED, "ACP HTTP connection closed")
        if len(self.pending_rpc) >= self._max_pending_rpc:
            msg = f"Too many pending outbound ACP requests (max_pending_rpc={self._max_pending_rpc})"
            raise ACPError(INTERNAL_ERROR, msg)

        self._next_request_id += 1
        req_id = f"http-{self._next_request_id}"
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.pending_rpc[req_id] = future

        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = self._normalize_params(params)

        effective_timeout = self._rpc_timeout_seconds if timeout is None else timeout
        try:
            await self._publisher(self.connection_id, payload)
            return await asyncio.wait_for(future, timeout=effective_timeout)
        except asyncio.TimeoutError as exc:
            msg = f"ACP outbound request {method!r} timed out after {effective_timeout}s"
            raise TimeoutError(msg) from exc
        finally:
            self.pending_rpc.pop(req_id, None)
            if not future.done():
                future.cancel()

    def resolve_response(self, payload: "dict[str, Any]") -> "bool":
        """Match an inbound JSON-RPC response payload to a pending outbound request.

        Args:
            payload: Decoded JSON-RPC 2.0 response dictionary.

        Returns:
            `True` when the response matched an active pending request, otherwise `False`.
        """
        raw_id = payload.get("id")
        if not _is_valid_request_id(raw_id):
            return False
        future = self.pending_rpc.get(raw_id)
        if future is None or future.done():
            return False

        if "error" in payload and payload["error"] is not None:
            raw_error = payload["error"]
            if isinstance(raw_error, dict):
                raw_code = raw_error.get("code", INTERNAL_ERROR)
                code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else INTERNAL_ERROR
                message = str(raw_error.get("message", "ACP error"))
                data = raw_error.get("data")
                future.set_exception(ACPError(code=code, message=message, data=data))
            else:
                future.set_exception(ACPError(code=INTERNAL_ERROR, message="Malformed JSON-RPC error response"))
        else:
            future.set_result(payload.get("result"))
        return True

    def close(self) -> "None":
        """Close the connection, cancel active turns, and fail pending RPCs with `ACPError`."""
        self.closed = True
        self.state.close()
        for future in tuple(self.pending_rpc.values()):
            if not future.done():
                future.set_exception(ACPError(ACP_REQUEST_CANCELLED, "ACP HTTP connection closed"))
        self.pending_rpc.clear()

    @staticmethod
    def _normalize_params(params: "Any") -> "Any":
        return decode_json(encode_json(params))


class ACPHTTPConnectionManager:
    """Manage owner-isolated ACP Streamable HTTP connections and SSE delivery.

    Connections, SSE streams, and pending client responses live in the worker
    process that handled `initialize`. Multi-worker deployments must route
    every request carrying that `Acp-Connection-Id` to the same worker.
    """

    __slots__ = (
        "_connection_ttl_seconds",
        "_connections",
        "_lock",
        "_max_connections",
        "_max_pending_rpc",
        "_max_streams_per_connection",
        "_queue_capacity",
        "_rpc_timeout_seconds",
        "_streams",
    )

    def __init__(
        self,
        *,
        max_connections: "int" = DEFAULT_HTTP_MAX_CONNECTIONS,
        connection_ttl_seconds: "int" = DEFAULT_HTTP_CONNECTION_TTL_SECONDS,
        queue_capacity: "int" = DEFAULT_HTTP_QUEUE_CAPACITY,
        max_pending_rpc: "int" = DEFAULT_HTTP_MAX_PENDING_RPC,
        max_streams_per_connection: "int" = DEFAULT_HTTP_MAX_STREAMS_PER_CONNECTION,
        rpc_timeout_seconds: "float" = DEFAULT_HTTP_RPC_TIMEOUT_SECONDS,
    ) -> "None":
        """Initialize the ACP Streamable HTTP connection manager.

        Args:
            max_connections: Maximum concurrent active HTTP connections.
            connection_ttl_seconds: Idle TTL in seconds before lazy eviction.
            queue_capacity: Maximum queued JSON-RPC frames per SSE stream.
            max_pending_rpc: Maximum concurrent outbound RPC requests per connection.
            max_streams_per_connection: Maximum concurrent SSE streams open per connection.
            rpc_timeout_seconds: Default timeout in seconds for outbound RPC requests.
        """
        self._max_connections = self._validate_positive_int("max_connections", max_connections)
        self._connection_ttl_seconds = self._validate_positive_int("connection_ttl_seconds", connection_ttl_seconds)
        self._queue_capacity = self._validate_positive_int("queue_capacity", queue_capacity)
        self._max_pending_rpc = self._validate_positive_int("max_pending_rpc", max_pending_rpc)
        self._max_streams_per_connection = self._validate_positive_int(
            "max_streams_per_connection", max_streams_per_connection
        )
        self._rpc_timeout_seconds = self._validate_positive_float("rpc_timeout_seconds", rpc_timeout_seconds)
        self._connections: dict[str, ACPHTTPConnection] = {}
        self._streams: dict[str, dict[str, _SSEStream]] = {}
        self._lock = asyncio.Lock()

    @property
    def active_connection_count(self) -> "int":
        """Number of currently registered ACP Streamable HTTP connections."""
        return len(self._connections)

    async def create_connection(
        self,
        *,
        owner_id: "str",
        state: "ACPConnectionState | None" = None,
    ) -> "ACPHTTPConnection":
        """Register and return a new owner-scoped ACP Streamable HTTP connection.

        Args:
            owner_id: Principal owner key scoping access to the connection.
            state: Optional pre-built `ACPConnectionState` to attach.

        Returns:
            Newly created `ACPHTTPConnection`.

        Raises:
            StreamLimitExceeded: If `max_connections` active connections are already open.
        """
        now = time.monotonic()
        async with self._lock:
            evicted = self._evict_expired_locked(now)
            if len(self._connections) >= self._max_connections:
                self._teardown_evicted(evicted)
                msg = f"ACP HTTP connection limit exceeded (max_connections={self._max_connections})"
                raise StreamLimitExceeded(msg)
            connection_id = str(uuid4())
            conn_state = state if state is not None else ACPConnectionState(owner=owner_id)
            conn = ACPHTTPConnection(
                connection_id=connection_id,
                owner_id=owner_id,
                state=conn_state,
                last_seen_at=now,
                publisher=self._publish_local,
                max_pending_rpc=self._max_pending_rpc,
                rpc_timeout_seconds=self._rpc_timeout_seconds,
            )
            self._connections[connection_id] = conn
            self._streams[connection_id] = {}
        self._teardown_evicted(evicted)
        return conn

    async def get_connection(self, connection_id: "str", *, owner_id: "str") -> "ACPHTTPConnection | None":
        """Look up an active owner-bound connection and refresh its `last_seen_at` timestamp.

        Args:
            connection_id: `Acp-Connection-Id` value to look up.
            owner_id: Caller principal owner key.

        Returns:
            Matching `ACPHTTPConnection`, or `None` when absent, expired, closed, or unowned.
        """
        now = time.monotonic()
        async with self._lock:
            evicted = self._evict_expired_locked(now)
            conn = self._connections.get(connection_id)
            if conn is None or conn.closed or conn.owner_id != owner_id:
                result: ACPHTTPConnection | None = None
            else:
                conn.last_seen_at = now
                result = conn
        self._teardown_evicted(evicted)
        return result

    async def open_sse_stream(
        self,
        connection_id: "str",
        *,
        owner_id: "str",
    ) -> "tuple[str, AsyncGenerator[dict[str, Any], None]]":
        """Open a bounded SSE frame stream for an active owner-scoped HTTP connection.

        Args:
            connection_id: `Acp-Connection-Id` value.
            owner_id: Caller principal owner key.

        Returns:
            A `(stream_id, async_generator)` tuple yielding JSON-RPC frame dicts.

        Raises:
            ACPError: With `ACP_RESOURCE_NOT_FOUND` when the connection is absent,
                expired, closed, or owned by a different principal.
        """
        now = time.monotonic()
        async with self._lock:
            evicted = self._evict_expired_locked(now)
            conn = self._connections.get(connection_id)
            if conn is None or conn.closed or conn.owner_id != owner_id:
                self._teardown_evicted(evicted)
                raise ACPError(ACP_RESOURCE_NOT_FOUND, "ACP HTTP connection not found")
            conn.last_seen_at = now
            conn_streams = self._streams.setdefault(connection_id, {})
            if len(conn_streams) >= self._max_streams_per_connection:
                self._teardown_evicted(evicted)
                msg = (
                    f"ACP HTTP SSE stream limit exceeded "
                    f"(max_streams_per_connection={self._max_streams_per_connection})"
                )
                raise StreamLimitExceeded(msg)
            stream_id = str(uuid4())
            stream = _SSEStream(
                stream_id=stream_id,
                connection_id=connection_id,
                queue=asyncio.Queue(maxsize=self._queue_capacity),
            )
            conn_streams[stream_id] = stream
        self._teardown_evicted(evicted)
        return stream_id, self._stream_events(stream)

    async def close_connection(self, connection_id: "str", *, owner_id: "str") -> "bool":
        """Close an owner-bound connection, wake its SSE streams, and remove it.

        Args:
            connection_id: `Acp-Connection-Id` value.
            owner_id: Caller principal owner key.

        Returns:
            `True` when an owned connection was closed, otherwise `False`.
        """
        async with self._lock:
            conn = self._connections.get(connection_id)
            if conn is None or conn.owner_id != owner_id:
                return False
            self._connections.pop(connection_id, None)
            streams = tuple(self._streams.pop(connection_id, {}).values())
        conn.close()
        for stream in streams:
            self._close_stream(stream)
        return True

    async def close_all(self) -> "None":
        """Close all active connections and SSE streams."""
        async with self._lock:
            connections = tuple(self._connections.values())
            all_streams = tuple(stream for mapping in self._streams.values() for stream in mapping.values())
            self._connections.clear()
            self._streams.clear()
        for conn in connections:
            conn.close()
        for stream in all_streams:
            self._close_stream(stream)

    async def _publish_local(self, connection_id: "str", frame: "dict[str, Any]") -> "None":
        now = time.monotonic()
        async with self._lock:
            conn = self._connections.get(connection_id)
            if conn is None or conn.closed:
                return
            conn.last_seen_at = now
            streams = tuple(self._streams.get(connection_id, {}).values())

        overflowed: list[_SSEStream] = []
        for stream in streams:
            if stream.closed:
                continue
            try:
                stream.queue.put_nowait(frame)
            except asyncio.QueueFull:
                overflowed.append(stream)

        if overflowed:
            async with self._lock:
                conn_streams = self._streams.get(connection_id)
                if conn_streams is not None:
                    for stream in overflowed:
                        conn_streams.pop(stream.stream_id, None)
            for stream in overflowed:
                _logger.warning("Closing slow ACP HTTP SSE stream %s after queue overflow", stream.stream_id)
                self._close_stream(stream)

    async def _stream_events(self, stream: "_SSEStream") -> "AsyncGenerator[dict[str, Any], None]":
        stream.active = True
        try:
            while True:
                if stream.closed and stream.queue.empty():
                    return
                message = await stream.queue.get()
                if message is _CLOSED or not isinstance(message, dict):
                    return
                yield message
        finally:
            stream.active = False
            await self._disconnect_stream(stream.connection_id, stream.stream_id)

    async def _disconnect_stream(self, connection_id: "str", stream_id: "str") -> "None":
        async with self._lock:
            conn_streams = self._streams.get(connection_id)
            stream = conn_streams.pop(stream_id, None) if conn_streams is not None else None
        if stream is not None:
            self._close_stream(stream)

    def _is_expired(self, conn: "ACPHTTPConnection", now: "float") -> "bool":
        streams = self._streams.get(conn.connection_id)
        if streams and any(stream.active for stream in streams.values()):
            return False
        return (now - conn.last_seen_at) > self._connection_ttl_seconds

    def _evict_expired_locked(self, now: "float") -> "list[tuple[ACPHTTPConnection, tuple[_SSEStream, ...]]]":
        expired_ids = [
            connection_id
            for connection_id, conn in self._connections.items()
            if conn.closed or self._is_expired(conn, now)
        ]
        evicted: list[tuple[ACPHTTPConnection, tuple[_SSEStream, ...]]] = []
        for connection_id in expired_ids:
            conn = self._connections.pop(connection_id)
            streams = tuple(self._streams.pop(connection_id, {}).values())
            evicted.append((conn, streams))
        return evicted

    @classmethod
    def _teardown_evicted(cls, evicted: "list[tuple[ACPHTTPConnection, tuple[_SSEStream, ...]]]") -> "None":
        for conn, streams in evicted:
            conn.close()
            for stream in streams:
                cls._close_stream(stream)

    @staticmethod
    def _close_stream(stream: "_SSEStream") -> "None":
        stream.closed = True
        with contextlib.suppress(asyncio.QueueFull):
            stream.queue.put_nowait(_CLOSED)

    @staticmethod
    def _validate_positive_int(name: "str", value: "int") -> "int":
        if isinstance(value, bool) or value <= 0:
            msg = f"{name} must be a positive integer, got {value!r}"
            raise ValueError(msg)
        return value

    @staticmethod
    def _validate_positive_float(name: "str", value: "float") -> "float":
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            msg = f"{name} must be a positive finite number, got {value!r}"
            raise ValueError(msg)
        return float(value)

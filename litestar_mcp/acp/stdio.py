"""Newline-delimited stdio transport and runner for Agent Client Protocol (ACP)."""

import contextlib
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio
from anyio.abc import ByteReceiveStream, ByteSendStream
from anyio.to_thread import run_sync as run_sync_in_worker_thread

from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.service import ACPConnectionState
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.core.context import ToolContext

if TYPE_CHECKING:
    from collections.abc import Mapping

    from litestar_mcp.acp.config import ACPConfig
    from litestar_mcp.acp.service import ACPService

__all__ = (
    "ACPStdioContext",
    "StdioACPTransport",
    "run_acp_stdio",
    "run_acp_stdio_async",
)

_DEFAULT_READ_CHUNK_BYTES = 65536


@dataclass(frozen=True, slots=True)
class ACPStdioContext:
    """Runtime identity context attached to standalone ACP stdio sessions."""

    owner_id: "str | None" = None
    """Optional explicit owner identifier scoping ACP sessions over stdio."""
    user: "Any" = None
    """Optional authenticated principal populated on `ToolContext.user`."""
    auth: "Any" = None
    """Optional authentication payload populated on `ToolContext.auth`."""
    state: "Mapping[str, Any] | None" = None
    """Optional initial state mapping copied into `ToolContext.state`."""


class _StdinByteReceiveStream(ByteReceiveStream):
    """AnyIO `ByteReceiveStream` adapter reading from `sys.stdin.buffer`."""

    def __init__(self, buffer: "Any | None" = None) -> "None":
        self._buffer = sys.stdin.buffer if buffer is None else buffer

    async def receive(self, max_bytes: "int" = _DEFAULT_READ_CHUNK_BYTES) -> "bytes":
        chunk = await run_sync_in_worker_thread(self._buffer.readline, max_bytes, abandon_on_cancel=True)
        if not chunk:
            raise anyio.EndOfStream
        return bytes(chunk)

    async def aclose(self) -> "None":
        return None


class _StdoutByteSendStream(ByteSendStream):
    """AnyIO `ByteSendStream` adapter writing to a captured binary stdout buffer."""

    def __init__(self, buffer: "Any | None" = None) -> "None":
        self._buffer = sys.stdout.buffer if buffer is None else buffer

    async def send(self, item: "bytes") -> "None":
        def _write() -> "None":
            self._buffer.write(item)
            self._buffer.flush()

        await run_sync_in_worker_thread(_write, abandon_on_cancel=True)

    async def aclose(self) -> "None":
        return None


def create_stdin_stream() -> "ByteReceiveStream":
    """Capture `sys.stdin.buffer` as an AnyIO `ByteReceiveStream`."""
    return _StdinByteReceiveStream(sys.stdin.buffer)


def create_stdout_stream() -> "ByteSendStream":
    """Capture `sys.stdout.buffer` as an AnyIO `ByteSendStream` before stdout redirection."""
    return _StdoutByteSendStream(sys.stdout.buffer)


class StdioACPTransport:
    """`ACPTransport` reading and writing newline-delimited JSON-RPC over AnyIO byte streams."""

    __slots__ = (
        "_buffer",
        "_closed",
        "_discarding_oversized",
        "_eof",
        "_max_message_bytes",
        "_receive_stream",
        "_send_stream",
    )

    def __init__(
        self,
        receive_stream: "ByteReceiveStream",
        send_stream: "ByteSendStream",
        *,
        max_message_bytes: "int" = 4 * 1024 * 1024,
    ) -> "None":
        """Initialize the newline-delimited stdio ACP transport.

        Args:
            receive_stream: Inbound `ByteReceiveStream` supplying NDJSON frames.
            send_stream: Outbound `ByteSendStream` receiving NDJSON frames.
            max_message_bytes: Maximum accepted inbound line size in bytes.
        """
        self._receive_stream = receive_stream
        self._send_stream = send_stream
        self._max_message_bytes = max_message_bytes
        self._buffer = bytearray()
        self._discarding_oversized = False
        self._eof = False
        self._closed = False

    async def receive_message(self) -> "bytes | str | None":
        """Read the next newline-delimited JSON-RPC line from the receive stream.

        Lines exceeding `max_message_bytes` are bounded in memory by draining
        until the next newline and returning an oversized sentinel payload so
        `ACPConnection` emits a JSON-RPC `-32600` error without growing memory.

        Returns:
            Raw line bytes without trailing line endings, or `None` on EOF.
        """
        if self._closed or self._eof:
            return None

        while True:
            buffered = self._pop_buffered_line()
            if buffered is not None:
                return buffered

            if len(self._buffer) > self._max_message_bytes:
                self._buffer.clear()
                self._discarding_oversized = True

            try:
                chunk = await self._receive_stream.receive(_DEFAULT_READ_CHUNK_BYTES)
            except anyio.EndOfStream:
                chunk = b""

            if not chunk:
                return self._finalize_eof()

            if self._discarding_oversized:
                nl = chunk.find(b"\n")
                if nl != -1:
                    self._buffer.extend(chunk[nl + 1 :])
                    self._discarding_oversized = False
                    return self._oversized_sentinel()
                continue

            self._buffer.extend(chunk)

    async def send_message(self, payload: "bytes") -> "None":
        """Write one JSON-RPC payload followed by a newline delimiter.

        Args:
            payload: UTF-8 encoded single-line JSON-RPC payload bytes.
        """
        if self._closed:
            return
        await self._send_stream.send(payload + b"\n")

    async def close(self) -> "None":
        """Mark the transport closed and release underlying streams."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._receive_stream.aclose()
        with contextlib.suppress(Exception):
            await self._send_stream.aclose()

    def _oversized_sentinel(self) -> "bytes":
        return b" " * (self._max_message_bytes + 1)

    def _pop_buffered_line(self) -> "bytes | None":
        while True:
            newline_idx = self._buffer.find(b"\n")
            if newline_idx == -1:
                return None
            if self._discarding_oversized:
                del self._buffer[: newline_idx + 1]
                self._discarding_oversized = False
                return self._oversized_sentinel()
            line = bytes(self._buffer[:newline_idx]).rstrip(b"\r")
            del self._buffer[: newline_idx + 1]
            if line.strip():
                return line

    def _finalize_eof(self) -> "bytes | None":
        self._eof = True
        if self._discarding_oversized:
            self._discarding_oversized = False
            return self._oversized_sentinel()
        trailing = bytes(self._buffer).rstrip(b"\r")
        self._buffer.clear()
        return trailing if trailing.strip() else None


def _build_stdio_state(context: "ACPStdioContext | None") -> "ACPConnectionState":
    """Construct an `ACPConnectionState` from an optional `ACPStdioContext`."""
    if context is None:
        return ACPConnectionState(owner=ANONYMOUS_OWNER)
    tool_ctx = ToolContext(
        user=context.user,
        auth=context.auth,
        state=dict(context.state) if context.state is not None else {},
    )
    owner = context.owner_id or tool_ctx.owner_key() or ANONYMOUS_OWNER
    return ACPConnectionState(owner=owner, context=tool_ctx)


async def run_acp_stdio_async(
    service: "ACPService",
    *,
    config: "ACPConfig | None" = None,
    receive_stream: "ByteReceiveStream | None" = None,
    send_stream: "ByteSendStream | None" = None,
    context: "ACPStdioContext | None" = None,
) -> "None":
    """Run an `ACPService` over newline-delimited JSON-RPC stdio byte streams.

    Args:
        service: Transport-agnostic `ACPService` instance.
        config: Optional `ACPConfig` override; defaults to `service.config`.
        receive_stream: Optional inbound `ByteReceiveStream`; defaults to `sys.stdin.buffer`.
        send_stream: Optional outbound `ByteSendStream`; defaults to `sys.stdout.buffer`.
        context: Optional `ACPStdioContext` providing owner, user, auth, and state.
    """
    effective_config = config if config is not None else service.config
    inbound = receive_stream if receive_stream is not None else create_stdin_stream()
    outbound = send_stream if send_stream is not None else create_stdout_stream()
    state = _build_stdio_state(context)
    transport = StdioACPTransport(
        inbound,
        outbound,
        max_message_bytes=effective_config.max_message_bytes,
    )

    async def _on_request(method: "str", params: "dict[str, Any]", conn: "ACPConnection") -> "Any":
        return await service.handle_request(method, params, conn, state)

    async def _on_notification(method: "str", params: "dict[str, Any]", conn: "ACPConnection") -> "None":
        await service.handle_notification(method, params, conn, state)

    connection = ACPConnection(
        transport,
        on_request=_on_request,
        on_notification=_on_notification,
        max_message_bytes=effective_config.max_message_bytes,
        max_pending_requests=effective_config.max_pending_requests,
        request_timeout=effective_config.client_rpc_timeout,
    )
    try:
        await connection.run()
    finally:
        state.cancel_all()
        await transport.close()


def run_acp_stdio(
    service: "ACPService",
    *,
    config: "ACPConfig | None" = None,
    context: "ACPStdioContext | None" = None,
) -> "None":
    """Synchronously run `run_acp_stdio_async` while redirecting stray stdout writes to stderr.

    Captures `sys.stdout.buffer` for JSON-RPC frames before redirecting Python's
    `sys.stdout` to `sys.stderr` so accidental prints never corrupt the protocol
    stream. Suppresses `KeyboardInterrupt` for clean CLI termination.

    Args:
        service: Transport-agnostic `ACPService` instance.
        config: Optional `ACPConfig` override; defaults to `service.config`.
        context: Optional `ACPStdioContext` providing owner, user, auth, and state.
    """
    inbound = create_stdin_stream()
    outbound = create_stdout_stream()

    async def _serve() -> "None":
        await run_acp_stdio_async(
            service,
            config=config,
            receive_stream=inbound,
            send_stream=outbound,
            context=context,
        )

    with contextlib.redirect_stdout(sys.stderr), contextlib.suppress(KeyboardInterrupt):
        anyio.run(_serve)

"""Bidirectional stdio-to-WebSocket bridge for Agent Client Protocol (ACP) endpoints."""

import asyncio
import inspect
import logging
import sys
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit, urlunsplit

import anyio
from anyio import get_cancelled_exc_class

from litestar_mcp.acp.stdio import create_stdin_stream, create_stdout_stream
from litestar_mcp.core.exceptions import BridgeConnectionError, BridgeMessageTooLargeError, MissingDependencyError
from litestar_mcp.mcp.bridge import BEARER_TOKEN_PREFIX, DEFAULT_AUTH_HEADER_NAME, TokenProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping

    from anyio.abc import ByteReceiveStream, ByteSendStream

__all__ = (
    "BEARER_TOKEN_PREFIX",
    "DEFAULT_ACP_MAX_MESSAGE_BYTES",
    "DEFAULT_AUTH_HEADER_NAME",
    "BridgeConnectionError",
    "BridgeMessageTooLargeError",
    "TokenProvider",
    "run_acp_bridge",
    "run_acp_ws_bridge",
)

DEFAULT_ACP_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
_READ_CHUNK_BYTES = 65536
_logger = logging.getLogger("litestar_mcp.acp.bridge")
_BASE_BRIDGE_ERRORS: "tuple[type[Exception], ...]" = (
    BridgeConnectionError,
    BridgeMessageTooLargeError,
    UnicodeDecodeError,
    OSError,
    RuntimeError,
    ValueError,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
)


def _load_websockets_client() -> "tuple[Callable[..., Any], type[Exception], type[Exception], type[Exception]]":
    """Lazily import `websockets` client symbols, raising `MissingDependencyError` if absent."""
    try:
        import websockets
        from websockets import exceptions as ws_exc_module
    except ImportError as exc:
        package = "websockets"
        raise MissingDependencyError(package, extra="acp") from exc
    return (
        cast("Callable[..., Any]", websockets.connect),
        cast("type[Exception]", ws_exc_module.ConnectionClosed),
        cast("type[Exception]", ws_exc_module.ConnectionClosedOK),
        cast("type[Exception]", ws_exc_module.WebSocketException),
    )


def _normalize_ws_url(url: "str") -> "str":
    """Convert `http://` and `https://` URLs to `ws://` and `wss://`."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        return urlunsplit(("ws", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    if scheme == "https":
        return urlunsplit(("wss", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    if scheme in {"ws", "wss"}:
        return url
    msg = f"Unsupported ACP WebSocket URL scheme: {url!r}"
    raise ValueError(msg)


async def _resolve_headers(
    *,
    headers: "Mapping[str, str] | None",
    token_provider: "TokenProvider | None",
    header_name: "str",
    token_prefix: "str",
) -> "dict[str, str]":
    """Build handshake headers and resolve any configured token provider."""
    resolved: dict[str, str] = dict(headers) if headers is not None else {}
    if token_provider is not None:
        token_result = token_provider()
        token = await token_result if inspect.isawaitable(token_result) else token_result
        if "\r" in token or "\n" in token:
            msg = "Authentication token must not contain newline characters"
            raise ValueError(msg)
        resolved[header_name] = f"{token_prefix}{token}"
    return resolved


async def _pump_stdin_to_ws(
    stdin_stream: "ByteReceiveStream",
    ws: "Any",
    *,
    max_message_bytes: "int",
) -> "None":
    """Read newline-delimited UTF-8 JSON-RPC lines from stdin and send as WebSocket text frames."""
    buffer = bytearray()
    while True:
        while (newline_idx := buffer.find(b"\n")) != -1:
            raw_line = bytes(buffer[:newline_idx]).rstrip(b"\r")
            del buffer[: newline_idx + 1]
            if len(raw_line) > max_message_bytes:
                raise BridgeMessageTooLargeError(max_message_bytes)
            if not raw_line.strip():
                continue
            await ws.send(raw_line.decode("utf-8"))

        if len(buffer) > max_message_bytes:
            raise BridgeMessageTooLargeError(max_message_bytes)

        try:
            chunk = await stdin_stream.receive(_READ_CHUNK_BYTES)
        except anyio.EndOfStream:
            break
        if not chunk:
            break
        buffer.extend(chunk)

    trailing = bytes(buffer).rstrip(b"\r")
    if len(trailing) > max_message_bytes:
        raise BridgeMessageTooLargeError(max_message_bytes)
    if trailing.strip():
        await ws.send(trailing.decode("utf-8"))


async def _pump_ws_to_stdout(
    ws: "Any",
    stdout_stream: "ByteSendStream",
    *,
    max_message_bytes: "int",
) -> "None":
    """Read WebSocket frames, enforce size bounds, and write newline-delimited frames to stdout."""
    async for frame in ws:
        raw_bytes = frame.encode("utf-8") if isinstance(frame, str) else bytes(frame)
        if len(raw_bytes) > max_message_bytes:
            raise BridgeMessageTooLargeError(max_message_bytes)
        if not raw_bytes.strip():
            continue
        await stdout_stream.send(raw_bytes.rstrip(b"\r\n") + b"\n")


async def _run_pump(
    coro: "Coroutine[Any, Any, None]",
    cancel_scope: "anyio.CancelScope",
    record_error: "Callable[[BaseException], None]",
    error_types: "tuple[type[Exception], ...]",
    closed_ok_types: "tuple[type[Exception], ...]",
) -> "None":
    """Run one bridge pump coroutine and cancel the sibling pump on completion or error."""
    try:
        await coro
    except get_cancelled_exc_class():
        raise
    except closed_ok_types:
        cancel_scope.cancel()
    except error_types as exc:
        _logger.debug("ACP bridge pump failed: %s", exc)
        record_error(exc)
        cancel_scope.cancel()
    else:
        cancel_scope.cancel()


async def run_acp_ws_bridge(
    url: "str",
    *,
    headers: "Mapping[str, str] | None" = None,
    token_provider: "TokenProvider | None" = None,
    header_name: "str" = DEFAULT_AUTH_HEADER_NAME,
    token_prefix: "str" = BEARER_TOKEN_PREFIX,
    max_message_bytes: "int" = DEFAULT_ACP_MAX_MESSAGE_BYTES,
    stdin: "ByteReceiveStream | None" = None,
    stdout: "ByteSendStream | None" = None,
    stderr: "Any | None" = None,
    connect_fn: "Callable[..., Any] | None" = None,
) -> "int":
    """Bridge local newline-delimited stdio JSON-RPC to a remote ACP WebSocket endpoint.

    Args:
        url: Target ACP endpoint URL (`ws://`, `wss://`, `http://`, or `https://`).
        headers: Optional static HTTP headers sent during the WebSocket handshake.
        token_provider: Optional sync or async callable returning a bearer token string.
        header_name: Header name populated when `token_provider` is set.
        token_prefix: Prefix prepended to the resolved token value.
        max_message_bytes: Maximum accepted byte length for a single inbound or outbound frame.
        stdin: Optional AnyIO `ByteReceiveStream`; defaults to `sys.stdin.buffer`.
        stdout: Optional AnyIO `ByteSendStream`; defaults to `sys.stdout.buffer`.
        stderr: Optional diagnostic text stream; defaults to `sys.stderr`.
        connect_fn: Optional WebSocket connector override for testing; defaults to `websockets.connect`.

    Returns:
        Exit code `0` on clean EOF or WebSocket close, or `1` on transport or size error.

    Raises:
        MissingDependencyError: If `connect_fn` is `None` and `websockets` is not installed.
        ValueError: If `url` has an unsupported scheme or `max_message_bytes` is not positive.
    """
    if isinstance(max_message_bytes, bool) or max_message_bytes <= 0:
        msg = "max_message_bytes must be a positive integer."
        raise ValueError(msg)

    ws_url = _normalize_ws_url(url)
    if connect_fn is None:
        connector, _, closed_ok_cls, ws_exc_cls = _load_websockets_client()
        error_types: tuple[type[Exception], ...] = (*_BASE_BRIDGE_ERRORS, ws_exc_cls)
        closed_ok_types: tuple[type[Exception], ...] = (closed_ok_cls,)
    else:
        connector = connect_fn
        error_types = _BASE_BRIDGE_ERRORS
        closed_ok_types = ()
    resolved_headers = await _resolve_headers(
        headers=headers,
        token_provider=token_provider,
        header_name=header_name,
        token_prefix=token_prefix,
    )

    stdin_stream = stdin if stdin is not None else create_stdin_stream()
    stdout_stream = stdout if stdout is not None else create_stdout_stream()
    stderr_stream = stderr if stderr is not None else sys.stderr
    error: BaseException | None = None

    def record_error(exc: "BaseException") -> "None":
        nonlocal error
        if error is None:
            error = exc

    try:
        async with (
            connector(ws_url, additional_headers=resolved_headers, max_size=max_message_bytes) as ws,
            anyio.create_task_group() as task_group,
        ):
            task_group.start_soon(
                _run_pump,
                _pump_stdin_to_ws(stdin_stream, ws, max_message_bytes=max_message_bytes),
                task_group.cancel_scope,
                record_error,
                error_types,
                closed_ok_types,
            )
            task_group.start_soon(
                _run_pump,
                _pump_ws_to_stdout(ws, stdout_stream, max_message_bytes=max_message_bytes),
                task_group.cancel_scope,
                record_error,
                error_types,
                closed_ok_types,
            )
    except error_types as exc:
        _logger.debug("ACP WebSocket bridge error: %s", exc)
        record_error(exc)

    if error is None:
        return 0

    stderr_stream.write(f"litestar acp bridge error: {error}\n")
    if hasattr(stderr_stream, "flush"):
        stderr_stream.flush()
    return 1


def run_acp_bridge(
    url: "str",
    *,
    headers: "Mapping[str, str] | None" = None,
    token_provider: "TokenProvider | None" = None,
    header_name: "str" = DEFAULT_AUTH_HEADER_NAME,
    token_prefix: "str" = BEARER_TOKEN_PREFIX,
    max_message_bytes: "int" = DEFAULT_ACP_MAX_MESSAGE_BYTES,
    stdout: "ByteSendStream | None" = None,
    stderr: "Any | None" = None,
) -> "int":
    """Synchronously run `run_acp_ws_bridge` for CLI integrations.

    Args:
        url: Target ACP endpoint URL (`ws://`, `wss://`, `http://`, or `https://`).
        headers: Optional static HTTP headers sent during the WebSocket handshake.
        token_provider: Optional sync or async callable returning a bearer token string.
        header_name: Header name populated when `token_provider` is set.
        token_prefix: Prefix prepended to the resolved token value.
        max_message_bytes: Maximum accepted byte length for a single inbound or outbound frame.
        stdout: Optional AnyIO `ByteSendStream`; defaults to `sys.stdout.buffer`.
        stderr: Optional diagnostic text stream; defaults to `sys.stderr`.

    Returns:
        Exit code `0` on clean EOF, WebSocket close, or `KeyboardInterrupt`; `1` on error.
    """
    try:
        return asyncio.run(
            run_acp_ws_bridge(
                url,
                headers=headers,
                token_provider=token_provider,
                header_name=header_name,
                token_prefix=token_prefix,
                max_message_bytes=max_message_bytes,
                stdout=stdout,
                stderr=stderr,
            )
        )
    except KeyboardInterrupt:
        return 0

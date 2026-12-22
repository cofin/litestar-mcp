"""Stdio to Streamable HTTP bridge for Litestar MCP endpoints."""

import asyncio
import contextlib
import inspect
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from types import TracebackType
from typing import Any

import anyio
import httpx2
from anyio import EndOfStream, get_cancelled_exc_class
from anyio.abc import ByteReceiveStream, ByteSendStream
from anyio.to_thread import run_sync as run_sync_in_worker_thread
from litestar.exceptions import SerializationException
from litestar.status_codes import HTTP_202_ACCEPTED, HTTP_401_UNAUTHORIZED, HTTP_405_METHOD_NOT_ALLOWED
from typing_extensions import Self

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.core.exceptions import BridgeConnectionError, BridgeMessageTooLargeError
from litestar_mcp.core.jsonrpc import JSONRPCError, error_response
from litestar_mcp.core.schema_builder import _HEADER_TOKEN, iter_mcp_header_fields
from litestar_mcp.core.serialization import from_json, to_json
from litestar_mcp.mcp.client import mcp_request_headers, mcp_request_timeout, prepare_mcp_request
from litestar_mcp.mcp.routes import (
    MCP_FALLBACK_SESSION_VERSION,
    MCP_METHOD_HEADER,
    MCP_PROTOCOL_VERSION,
    MCP_PROTOCOL_VERSION_HEADER,
    MCP_SESSION_ID_HEADER,
    encode_mcp_header_value,
)

TokenProvider = Callable[[], str] | Callable[[], Awaitable[str]]
BRIDGE_ERROR = -32001
DEFAULT_MAX_STDIN_MESSAGE_SIZE = 16 * 1024 * 1024
_DEFAULT_CLIENT_INFO = {"name": "litestar-mcp-stdio-bridge", "version": __version__}
_SEQUENTIAL_BRIDGE_METHODS = frozenset(
    {"initialize", "resources/subscribe", "resources/unsubscribe", "logging/setLevel"}
)
BEARER_TOKEN_PREFIX = "Bearer "  # noqa: S105
DEFAULT_AUTH_HEADER_NAME = "Authorization"
_MAX_PAGINATION_PAGES = 1000

__all__ = (
    "BEARER_TOKEN_PREFIX",
    "BRIDGE_ERROR",
    "DEFAULT_AUTH_HEADER_NAME",
    "DEFAULT_MAX_STDIN_MESSAGE_SIZE",
    "BridgeConnectionError",
    "BridgeMessageTooLargeError",
    "TokenProvider",
    "run_bridge",
    "run_stdio_streamable_http_bridge",
)


async def run_stdio_streamable_http_bridge(
    endpoint: str,
    *,
    transport: "httpx2.AsyncBaseTransport | None" = None,
    client_info: "Mapping[str, str] | None" = None,
    headers: Mapping[str, str] | None = None,
    token_provider: TokenProvider | None = None,
    header_name: str = DEFAULT_AUTH_HEADER_NAME,
    token_prefix: str = BEARER_TOKEN_PREFIX,
    timeout: float = 30.0,  # noqa: ASYNC109
    sse_read_timeout: float | None = 300.0,
    stdin: ByteReceiveStream | None = None,
    stdout: ByteSendStream | None = None,
    stderr: Any | None = None,
    max_message_size: int = DEFAULT_MAX_STDIN_MESSAGE_SIZE,
) -> int:
    """Bridge local stdio JSON-RPC to a Litestar Streamable HTTP MCP endpoint.

    Args:
        endpoint: Full MCP Streamable HTTP endpoint URL.
        transport: Optional httpx2 transport. Pass
            `litestar_mcp.mcp.stdio.ASGIStreamingTransport` to serve an
            in-process ASGI app instead of a remote endpoint.
        client_info: Default ``io.modelcontextprotocol/clientInfo`` injected
            into requests that do not carry one.
        headers: Static HTTP headers sent to the endpoint.
        token_provider: Optional callable that returns a fresh token per request.
        header_name: Header used for token auth.
        token_prefix: Prefix prepended to token values.
        timeout: HTTP connect, write, and pool timeout in seconds.
        sse_read_timeout: Read timeout for streaming SSE responses. ``None``
            or ``0`` disables quiet-period timeouts for server streams.
        stdin: Optional byte receive stream for tests or embedding.
        stdout: Optional byte send stream for tests or embedding.
        stderr: Optional diagnostic text stream. Defaults to ``sys.stderr``.
        max_message_size: Maximum bytes allowed for one newline-delimited
            JSON-RPC message, applied both to stdin lines and to server-sent
            events read from the endpoint. Set to ``-1`` to disable the limit.

    Returns:
        Process-style exit code. ``0`` means clean EOF/shutdown; non-zero means
        a transport or pump error was surfaced to the local stdio client.
    """
    stdin_stream: ByteReceiveStream = stdin if stdin is not None else _StdinByteReceiveStream()
    stdout_stream: ByteSendStream = stdout if stdout is not None else _StdoutByteSendStream()
    stderr_stream = stderr or sys.stderr
    auth = (
        _TokenProviderAuth(token_provider, header_name=header_name, token_prefix=token_prefix)
        if token_provider is not None
        else None
    )
    error: BaseException | None = None

    try:
        async with (
            _StreamableHTTPBridgeClient(
                endpoint,
                transport=transport,
                client_info=client_info,
                headers=headers,
                auth=auth,
                timeout=timeout,
                sse_read_timeout=_normalize_sse_read_timeout(sse_read_timeout),
                stdout=stdout_stream,
                stderr=stderr_stream,
                max_event_size=None if max_message_size < 0 else max_message_size,
            ) as bridge_client,
            anyio.create_task_group() as task_group,
        ):

            def record_error(exc: BaseException) -> None:
                nonlocal error
                if error is None:
                    error = exc

            task_group.start_soon(
                _run_bridge_pump,
                _pump_stdin_to_remote(
                    stdin_stream,
                    bridge_client,
                    max_message_size=max_message_size,
                ),
                task_group.cancel_scope,
                record_error,
                True,
            )
    except Exception as exc:  # noqa: BLE001
        error = exc

    if error is None:
        return 0

    await _write_bridge_error(stdout_stream, str(error))
    stderr_stream.write(f"litestar mcp bridge transport error: {error}\n")
    return 1


def run_bridge(
    endpoint: str,
    *,
    headers: Mapping[str, str] | None = None,
    token_provider: TokenProvider | None = None,
    header_name: str = DEFAULT_AUTH_HEADER_NAME,
    token_prefix: str = BEARER_TOKEN_PREFIX,
    timeout: float = 30.0,
    sse_read_timeout: float | None = 300.0,
    stdout: ByteSendStream | None = None,
    stderr: Any | None = None,
    max_message_size: int = DEFAULT_MAX_STDIN_MESSAGE_SIZE,
) -> int:
    """Synchronously run the stdio bridge for CLI integrations."""
    try:
        return asyncio.run(
            run_stdio_streamable_http_bridge(
                endpoint,
                headers=headers,
                token_provider=token_provider,
                header_name=header_name,
                token_prefix=token_prefix,
                timeout=timeout,
                sse_read_timeout=sse_read_timeout,
                stdout=stdout,
                stderr=stderr,
                max_message_size=max_message_size,
            )
        )
    except KeyboardInterrupt:
        return 0


class _TokenProviderAuth(httpx2.Auth):
    """Resolve a bearer-style token per request and retry once on 401."""

    def __init__(self, token_provider: TokenProvider, *, header_name: str, token_prefix: str) -> None:
        self._token_provider = token_provider
        self._header_name = header_name
        self._token_prefix = token_prefix

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers[self._header_name] = await self._header_value()
        response = yield request
        if response.status_code == HTTP_401_UNAUTHORIZED:
            await response.aread()
            request.headers[self._header_name] = await self._header_value()
            yield request

    async def _header_value(self) -> str:
        if inspect.iscoroutinefunction(self._token_provider):
            token = await self._token_provider()
        else:
            token = await run_sync_in_worker_thread(self._token_provider)
        if inspect.isawaitable(token):
            token = await token
        return f"{self._token_prefix}{token}"


class _StreamableHTTPBridgeClient:
    """Minimal Streamable HTTP client for the stdio bridge."""

    def __init__(
        self,
        endpoint: str,
        *,
        headers: Mapping[str, str] | None,
        auth: httpx2.Auth | None,
        transport: "httpx2.AsyncBaseTransport | None" = None,
        client_info: "Mapping[str, str] | None" = None,
        timeout: float,
        sse_read_timeout: float | None,
        stdout: ByteSendStream,
        stderr: Any,
        max_event_size: int | None,
        follow_redirects: bool = False,
    ) -> None:
        self._endpoint = endpoint
        self._stdout = stdout
        self._stderr = stderr
        self._max_event_size = max_event_size
        self._client_info: dict[str, str] = dict(client_info or _DEFAULT_CLIENT_INFO)
        self._client = httpx2.AsyncClient(
            headers=dict(headers or {}),
            timeout=httpx2.Timeout(timeout, read=sse_read_timeout),
            auth=auth,
            follow_redirects=follow_redirects,
            transport=transport,
        )
        self._tool_headers: dict[str, list[tuple[tuple[str, ...], str]]] | None = None
        self._tool_headers_lock = asyncio.Lock()
        self._inflight: dict[Any, anyio.CancelScope] = {}
        self._inflight_lock = asyncio.Lock()
        self._stdout_lock = asyncio.Lock()
        self._subscriptions: set[Any] = set()
        self._stdin_closed = False
        self._session_id: str | None = None
        self._negotiated_version: str | None = None
        self._event_stream_task: asyncio.Task[None] | None = None
        self._event_stream_ready: asyncio.Event = asyncio.Event()

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()
        await self._client.__aexit__(exc_type, exc_val, exc_tb)

    async def close(self) -> None:
        async with self._inflight_lock:
            scopes = tuple(self._inflight.values())
            self._inflight.clear()
        for scope in scopes:
            scope.cancel()
        await self._stop_session_event_stream()
        session_id = self._session_id
        self._session_id = None
        if session_id is not None:
            delete_headers = {
                MCP_PROTOCOL_VERSION_HEADER: self._negotiated_version or MCP_FALLBACK_SESSION_VERSION,
                MCP_SESSION_ID_HEADER: session_id,
            }
            with anyio.CancelScope(shield=True), contextlib.suppress(httpx2.HTTPError, RuntimeError):
                await self._client.delete(self._endpoint, headers=delete_headers)

    async def post_message(self, message: dict[str, Any]) -> None:
        """Forward a stdio JSON-RPC message over Streamable HTTP and stream responses.

        JSON-RPC error envelopes that arrive with 4xx HTTP statuses are forwarded
        as protocol responses on stdout, whereas non-JSON-RPC error payloads
        raise HTTP status errors.
        """
        if message.get("method") == "notifications/cancelled":
            params = message.get("params")
            if isinstance(params, dict):
                await self.cancel_request(params.get("requestId"))
            return
        if message.get("method") == "subscriptions/listen":
            if self._stdin_closed:
                return
            raw_id = message.get("id")
            if _is_trackable_request_id(raw_id):
                self._subscriptions.add(raw_id)
        is_initialize = message.get("method") == "initialize"
        if is_initialize:
            await self._stop_session_event_stream()
            self._negotiated_version = None
            self._session_id = None
            self._tool_headers = None
        prepared = self._prepare_message(message)
        headers = await self._mcp_headers(prepared)
        request_id = prepared.get("id")
        trackable_id = _is_trackable_request_id(request_id)
        cancel_scope = anyio.CancelScope()
        if trackable_id:
            async with self._inflight_lock:
                self._inflight[request_id] = cancel_scope
        try:
            with cancel_scope:
                should_open_stream = await self._send_post(
                    prepared,
                    headers=headers,
                    request_id=request_id,
                    is_initialize=is_initialize,
                )
                if should_open_stream:
                    await self._start_session_event_stream()
        except (httpx2.ConnectError, httpx2.ConnectTimeout) as exc:
            raise BridgeConnectionError(self._endpoint) from exc
        finally:
            if trackable_id:
                self._subscriptions.discard(request_id)
                async with self._inflight_lock:
                    self._inflight.pop(request_id, None)

    async def cancel_request(self, request_id: Any) -> None:
        """Close the HTTP response stream associated with a stdio request."""
        if not _is_trackable_request_id(request_id):
            return
        async with self._inflight_lock:
            scope = self._inflight.get(request_id)
        if scope is not None:
            scope.cancel()

    async def close_subscriptions(self) -> None:
        """Cancel open ``subscriptions/listen`` streams once local stdin has reached EOF."""
        self._stdin_closed = True
        async with self._inflight_lock:
            scopes = [self._inflight[request_id] for request_id in self._subscriptions if request_id in self._inflight]
        for scope in scopes:
            scope.cancel()

    async def _send_post(
        self,
        prepared: dict[str, Any],
        *,
        headers: dict[str, str],
        request_id: Any,
        is_initialize: bool,
    ) -> bool:
        async with self._client.stream(
            "POST",
            self._endpoint,
            json=prepared,
            headers=headers,
            timeout=mcp_request_timeout(prepared.get("method"), self._client.timeout),
        ) as response:
            if response.status_code == HTTP_202_ACCEPTED:
                return False
            content_type = response.headers.get("content-type", "").lower()
            if content_type.startswith("application/json"):
                try:
                    payload = from_json(await response.aread())
                except SerializationException:
                    response.raise_for_status()
                    raise
                if not (isinstance(payload, dict) and payload.get("jsonrpc") == "2.0"):
                    response.raise_for_status()
                    msg = "Unexpected non-JSON-RPC 2.0 application/json response"
                    raise RuntimeError(msg)
                should_open = (
                    self._record_initialize_result(payload, response.headers)
                    if is_initialize and request_id is not None
                    else False
                )
                if request_id is not None:
                    async with self._stdout_lock:
                        await _write_json_line(self._stdout, payload)
                return should_open
            response.raise_for_status()
            if content_type.startswith("text/event-stream"):
                matched = await self._consume_sse_response(response, expected_id=request_id)
                return self._record_initialize_result(matched, response.headers) if is_initialize else False
            msg = f"Unexpected Streamable HTTP content type: {content_type or '<empty>'}"
            raise RuntimeError(msg)

    def _record_initialize_result(self, payload: Any, headers: httpx2.Headers) -> bool:
        if not isinstance(payload, dict) or "error" in payload:
            return False
        result = payload.get("result")
        if not isinstance(result, dict):
            return False
        negotiated = result.get("protocolVersion")
        if not isinstance(negotiated, str) or not negotiated:
            return False
        if negotiated == MCP_PROTOCOL_VERSION:
            self._negotiated_version = MCP_PROTOCOL_VERSION
            self._session_id = None
            return False
        self._negotiated_version = negotiated
        raw_sid = headers.get(MCP_SESSION_ID_HEADER)
        if isinstance(raw_sid, str) and raw_sid.strip():
            self._session_id = raw_sid.strip()
            return not self._stdin_closed
        self._session_id = None
        return False

    async def _stop_session_event_stream(self) -> None:
        event_task = self._event_stream_task
        self._event_stream_task = None
        if event_task is not None:
            event_task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(event_task, return_exceptions=True)

    async def _start_session_event_stream(self) -> None:
        if self._event_stream_task is not None and not self._event_stream_task.done():
            return
        self._event_stream_ready.clear()
        self._event_stream_task = asyncio.create_task(self._listen_event_stream())
        await self._event_stream_ready.wait()

    async def _listen_event_stream(self) -> None:
        session_id = self._session_id
        protocol_version = self._negotiated_version or MCP_FALLBACK_SESSION_VERSION
        req_headers: dict[str, str] = {
            "Accept": "text/event-stream",
            MCP_PROTOCOL_VERSION_HEADER: protocol_version,
        }
        if session_id:
            req_headers[MCP_SESSION_ID_HEADER] = session_id
        try:
            async with self._client.stream("GET", self._endpoint, headers=req_headers) as response:
                if response.status_code == HTTP_405_METHOD_NOT_ALLOWED:
                    await response.aread()
                    self._event_stream_ready.set()
                    return
                response.raise_for_status()
                self._event_stream_ready.set()
                content_type = response.headers.get("content-type", "").lower()
                if not content_type.startswith("text/event-stream"):
                    return
                async for event in httpx2.EventSource(response, max_event_size=self._max_event_size):
                    if not event.data:
                        continue
                    payload = from_json(event.data)
                    if isinstance(payload, dict):
                        async with self._stdout_lock:
                            await _write_json_line(self._stdout, payload)
        except get_cancelled_exc_class():
            raise
        except (httpx2.HTTPError, SerializationException, RuntimeError) as exc:
            if not self._stdin_closed:
                self._stderr.write(f"litestar mcp bridge sse stream stopped: {exc}\n")
        finally:
            self._event_stream_ready.set()

    async def _mcp_headers(self, message: dict[str, Any]) -> dict[str, str]:
        if self._is_legacy_handshake_or_ping(message) and message.get("method") == "initialize":
            return {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
        if self._negotiated_version is not None and self._negotiated_version != MCP_PROTOCOL_VERSION:
            return mcp_request_headers(
                message,
                protocol_version=self._negotiated_version,
                session_id=self._session_id,
            )
        if self._is_legacy_handshake_or_ping(message):
            return mcp_request_headers(
                message,
                protocol_version=MCP_FALLBACK_SESSION_VERSION,
                session_id=self._session_id,
            )
        headers = mcp_request_headers(message)
        method = str(message.get("method", ""))
        params = message.get("params")
        if isinstance(params, dict) and method == "tools/call":
            headers.update(await self._custom_tool_headers(params))
        return headers

    def _prepare_message(self, message: dict[str, Any]) -> dict[str, Any]:
        if self._negotiated_version is not None and self._negotiated_version != MCP_PROTOCOL_VERSION:
            return prepare_mcp_request(
                message,
                client_info=self._client_info,
                protocol_version=self._negotiated_version,
            )
        if self._is_legacy_handshake_or_ping(message):
            return dict(message)
        return prepare_mcp_request(message, client_info=self._client_info)

    @staticmethod
    def _is_legacy_handshake_or_ping(message: dict[str, Any]) -> bool:
        """Return whether ``message`` belongs to the `2025-*` handshake.

        `2026-07-28` has no `initialize`, so that method is always legacy.
        """
        method = message.get("method")
        if method != "ping":
            return method == "initialize"
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        return not (isinstance(meta, dict) and "io.modelcontextprotocol/protocolVersion" in meta)

    async def _custom_tool_headers(self, params: dict[str, Any]) -> dict[str, str]:
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return {}
        if self._tool_headers is None:
            await self._load_tool_headers()
        headers: dict[str, str] = {}
        for path, header_name in (self._tool_headers or {}).get(tool_name, ()):
            if not _HEADER_TOKEN.fullmatch(header_name):
                continue
            value: Any = arguments
            for part in path:
                if not isinstance(value, dict) or part not in value:
                    break
                value = value[part]
            else:
                if value is not None:
                    rendered = ("true" if value else "false") if isinstance(value, bool) else str(value)
                    headers[f"Mcp-Param-{header_name}"] = encode_mcp_header_value(rendered)
        return headers

    async def _load_tool_headers(self) -> None:
        async with self._tool_headers_lock:
            if self._tool_headers is not None:
                return
            cache: dict[str, list[tuple[tuple[str, ...], str]]] = {}
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for page in range(_MAX_PAGINATION_PAGES):
                params = {"cursor": cursor} if cursor is not None else {}
                request = self._prepare_message(
                    {
                        "jsonrpc": "2.0",
                        "id": f"litestar-mcp-schema-cache-{page}",
                        "method": "tools/list",
                        "params": params,
                    }
                )
                response = await self._client.post(
                    self._endpoint,
                    json=request,
                    headers={
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                        MCP_PROTOCOL_VERSION_HEADER: MCP_PROTOCOL_VERSION,
                        MCP_METHOD_HEADER: "tools/list",
                    },
                )
                response.raise_for_status()
                payload = from_json(response.content)
                result = payload.get("result") if isinstance(payload, dict) else None
                for tool in result.get("tools", ()) if isinstance(result, dict) else ():
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                        raw_schema = tool.get("inputSchema")
                        cache[tool["name"]] = (
                            [
                                (path, header)
                                for path, header, _ in iter_mcp_header_fields(raw_schema)
                                if _HEADER_TOKEN.fullmatch(header)
                            ]
                            if isinstance(raw_schema, dict)
                            else []
                        )
                next_cursor = result.get("nextCursor") if isinstance(result, dict) else None
                if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            self._tool_headers = cache

    async def _consume_sse_response(
        self, response: httpx2.Response, *, expected_id: Any | None
    ) -> dict[str, Any] | None:
        async for event in httpx2.EventSource(response, max_event_size=self._max_event_size):
            if not event.data:
                continue
            payload = from_json(event.data)
            if expected_id is not None or (isinstance(payload, dict) and "method" in payload):
                async with self._stdout_lock:
                    await _write_json_line(self._stdout, payload)
            if expected_id is not None and isinstance(payload, dict) and payload.get("id") == expected_id:
                return payload
        return None


class _StdinByteReceiveStream(ByteReceiveStream):
    async def receive(self, max_bytes: int = 65536) -> bytes:
        return await run_sync_in_worker_thread(sys.stdin.buffer.readline, max_bytes, abandon_on_cancel=True)

    async def aclose(self) -> None:
        return None


class _StdoutByteSendStream(ByteSendStream):
    async def send(self, item: bytes) -> None:
        def write() -> None:
            sys.stdout.buffer.write(item)
            sys.stdout.buffer.flush()

        await run_sync_in_worker_thread(write, abandon_on_cancel=True)

    async def aclose(self) -> None:
        return None


async def _run_bridge_pump(
    awaitable: Awaitable[None],
    cancel_scope: anyio.CancelScope,
    record_error: Callable[[BaseException], None],
    terminal: bool,
) -> None:
    try:
        await awaitable
    except get_cancelled_exc_class():
        raise
    except Exception as exc:  # noqa: BLE001
        record_error(_unwrap_exception_group(exc))
        cancel_scope.cancel()
    else:
        if terminal:
            cancel_scope.cancel()


async def _pump_stdin_to_remote(
    stdin: ByteReceiveStream,
    bridge_client: _StreamableHTTPBridgeClient,
    *,
    max_message_size: int,
) -> None:
    async with anyio.create_task_group() as task_group:
        async for line in _iter_stdin_lines(stdin, max_message_size=max_message_size):
            if not line.strip():
                continue
            raw = from_json(line)
            if not isinstance(raw, dict):
                msg = "JSON-RPC messages must be JSON objects"
                raise TypeError(msg)
            if raw.get("method") in _SEQUENTIAL_BRIDGE_METHODS:
                await bridge_client.post_message(raw)
            else:
                task_group.start_soon(bridge_client.post_message, raw)
        await bridge_client.close_subscriptions()


def _is_trackable_request_id(request_id: Any) -> bool:
    """Return whether `request_id` is a valid hashable JSON-RPC identifier."""
    return isinstance(request_id, (str, int, float)) and not isinstance(request_id, bool)


async def _iter_stdin_lines(stdin: ByteReceiveStream, *, max_message_size: int) -> AsyncIterator[bytes]:
    buffer = bytearray()
    while True:
        try:
            chunk = await stdin.receive(65536)
        except EndOfStream:
            chunk = b""
        if not chunk:
            if buffer:
                if max_message_size > 0 and len(buffer) > max_message_size:
                    raise BridgeMessageTooLargeError(max_message_size)
                yield bytes(buffer)
            return
        buffer.extend(chunk)
        while True:
            newline_index = buffer.find(b"\n")
            if newline_index < 0:
                break
            line_len = newline_index + 1
            if max_message_size > 0 and line_len > max_message_size:
                raise BridgeMessageTooLargeError(max_message_size)
            yield bytes(buffer[:line_len])
            del buffer[:line_len]
        if max_message_size > 0 and len(buffer) > max_message_size:
            raise BridgeMessageTooLargeError(max_message_size)


async def _write_bridge_error(stdout: ByteSendStream, message: str) -> None:
    await _write_json_line(stdout, error_response(None, JSONRPCError(code=BRIDGE_ERROR, message=message)))


async def _write_json_line(stdout: ByteSendStream, payload: dict[str, Any]) -> None:
    await stdout.send(to_json(payload, as_bytes=True) + b"\n")


def _normalize_sse_read_timeout(value: float | None) -> float | None:
    return None if value is None or value <= 0 else value


def _unwrap_exception_group(exc: BaseException) -> BaseException:
    while exceptions := getattr(exc, "exceptions", None):
        exc = exceptions[0]
    return exc

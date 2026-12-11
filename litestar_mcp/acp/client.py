# ruff: noqa: ASYNC109
"""Async Python client for Agent Client Protocol (ACP) over stdio, WebSocket, or in-memory connections."""

import asyncio
import contextlib
import inspect
import math
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.acp.bridge import (
    BEARER_TOKEN_PREFIX,
    DEFAULT_ACP_MAX_MESSAGE_BYTES,
    DEFAULT_AUTH_HEADER_NAME,
    TokenProvider,
    _load_websockets_client,
    _resolve_headers,
)
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import ACP_PROTOCOL_VERSION, ACP_RESOURCE_NOT_FOUND, ACPError
from litestar_mcp.acp.stdio import StdioACPTransport
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND

if TYPE_CHECKING:
    from anyio.abc import Process
    from typing_extensions import Self

    from litestar_mcp.acp.handlers import FilesystemHandler, TerminalHandler

__all__ = (
    "ACPClient",
    "PermissionHandler",
    "SessionUpdateHandler",
    "TokenProvider",
)

PermissionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
"""Async callback handling inbound `session/request_permission` requests."""

SessionUpdateHandler = Callable[[dict[str, Any]], Awaitable[None] | None]
"""Sync or async callback receiving streamed `session/update` payloads during `prompt`."""

_DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
_SUBPROCESS_GRACE_SECONDS = 1.0
_CANCEL_NOTIFY_GRACE_SECONDS = 1.0


class _ClientWebSocketACPTransport:
    """`ACPTransport` adapter over an outbound `websockets` client connection."""

    __slots__ = ("_closed", "_closed_exc_types", "_ws")

    def __init__(
        self,
        ws: Any,
        *,
        closed_exc_types: tuple[type[BaseException], ...] = (),
    ) -> None:
        self._ws = ws
        self._closed_exc_types = closed_exc_types
        self._closed = False

    async def receive_message(self) -> bytes | str | None:
        """Receive one WebSocket frame, returning `None` on close or EOF."""
        if self._closed:
            return None
        try:
            frame = await self._ws.recv()
        except (anyio.EndOfStream, EOFError, StopAsyncIteration):
            self._closed = True
            return None
        except self._closed_exc_types:
            self._closed = True
            return None
        if frame is None:
            self._closed = True
            return None
        return bytes(frame) if isinstance(frame, (bytes, bytearray, memoryview)) else str(frame)

    async def send_message(self, payload: bytes) -> None:
        """Send one UTF-8 JSON-RPC text frame over the outbound WebSocket."""
        if self._closed:
            return
        await self._ws.send(payload.decode("utf-8"))

    async def close(self) -> None:
        """Idempotently close the underlying WebSocket connection."""
        if self._closed:
            return
        self._closed = True
        close_fn = getattr(self._ws, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                result = close_fn()
                if inspect.isawaitable(result):
                    await result


class ACPClient:
    """Async Python client for Agent Client Protocol (ACP, protocolVersion 1).

    Defaults `fs_handler=None`, `terminal_handler=None`, and
    `permission_handler=None` so inbound agent callbacks fail closed unless
    explicitly opted in.
    """

    __slots__ = (
        "_client_info",
        "_closed",
        "_connection",
        "_fs_handler",
        "_permission_handler",
        "_terminal_handler",
        "_update_listeners",
    )

    def __init__(
        self,
        connection: ACPConnection,
        *,
        fs_handler: "FilesystemHandler | None" = None,
        terminal_handler: "TerminalHandler | None" = None,
        permission_handler: PermissionHandler | None = None,
        client_info: Mapping[str, str] | None = None,
    ) -> None:
        """Initialize an `ACPClient` over an `ACPConnection`.

        Args:
            connection: Bidirectional `ACPConnection` handling JSON-RPC 2.0 framing.
            fs_handler: Optional client-side filesystem handler for `fs/*` callbacks.
            terminal_handler: Optional client-side terminal handler for `terminal/*` callbacks.
            permission_handler: Optional async callback for `session/request_permission`.
            client_info: Optional implementation metadata advertised in `initialize`.
        """
        self._connection = connection
        self._fs_handler = fs_handler
        self._terminal_handler = terminal_handler
        self._permission_handler = permission_handler
        self._client_info: dict[str, str] = (
            dict(client_info) if client_info is not None else {"name": "litestar-mcp", "version": __version__}
        )
        self._update_listeners: dict[str, list[SessionUpdateHandler]] = {}
        self._closed = False
        self._connection.set_handlers(
            on_request=self._handle_request,
            on_notification=self._handle_notification,
        )

    @property
    def connection(self) -> ACPConnection:
        """Underlying bidirectional `ACPConnection`."""
        return self._connection

    async def __aenter__(self) -> "Self":
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit the async context manager and release client resources."""
        await self.aclose()

    async def aclose(self) -> None:
        """Idempotently close the connection and any attached terminal handler."""
        if self._closed:
            return
        self._closed = True
        self._update_listeners.clear()
        try:
            await self._connection.close()
        finally:
            if self._terminal_handler is not None:
                await self._terminal_handler.aclose()

    @classmethod
    @asynccontextmanager
    async def from_connection(
        cls,
        connection: ACPConnection,
        *,
        fs_handler: "FilesystemHandler | None" = None,
        terminal_handler: "TerminalHandler | None" = None,
        permission_handler: PermissionHandler | None = None,
        client_info: Mapping[str, str] | None = None,
    ) -> AsyncIterator["ACPClient"]:
        """Attach an `ACPClient` to an existing `ACPConnection`.

        Starts `connection.run()` in a background task group if it is not already
        running, and closes the client on context exit.

        Args:
            connection: Existing `ACPConnection` instance.
            fs_handler: Optional client-side filesystem handler.
            terminal_handler: Optional client-side terminal handler.
            permission_handler: Optional async permission request handler.
            client_info: Optional client implementation metadata.

        Yields:
            Connected `ACPClient` instance.
        """
        client = cls(
            connection,
            fs_handler=fs_handler,
            terminal_handler=terminal_handler,
            permission_handler=permission_handler,
            client_info=client_info,
        )
        if connection.is_running:
            try:
                yield client
            finally:
                with anyio.CancelScope(shield=True):
                    await client.aclose()
            return

        async with cls._run_client_session(client, connection) as active_client:
            yield active_client

    @classmethod
    @asynccontextmanager
    async def from_subprocess(
        cls,
        command: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        fs_handler: "FilesystemHandler | None" = None,
        terminal_handler: "TerminalHandler | None" = None,
        permission_handler: PermissionHandler | None = None,
        client_info: Mapping[str, str] | None = None,
        max_message_bytes: int = DEFAULT_ACP_MAX_MESSAGE_BYTES,
        request_timeout: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> AsyncIterator["ACPClient"]:
        """Spawn a local ACP agent subprocess and connect over newline-delimited stdio JSON-RPC.

        Args:
            command: Command and arguments executed without a shell.
            cwd: Optional working directory for the subprocess.
            env: Optional environment mapping for the subprocess.
            fs_handler: Optional client-side filesystem handler.
            terminal_handler: Optional client-side terminal handler.
            permission_handler: Optional async permission request handler.
            client_info: Optional client implementation metadata.
            max_message_bytes: Maximum accepted JSON-RPC frame size in bytes.
            request_timeout: Timeout in seconds for requests other than `prompt`.

        Yields:
            Connected `ACPClient` instance.
        """
        if not command:
            msg = "command must be a non-empty sequence of strings"
            raise ValueError(msg)

        process = await anyio.open_process(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=cwd,
            env=dict(env) if env is not None else None,
        )
        try:
            if process.stdout is None or process.stdin is None:
                msg = "Subprocess stdin/stdout pipes are unavailable"
                raise RuntimeError(msg)
            transport = StdioACPTransport(
                process.stdout,
                process.stdin,
                max_message_bytes=max_message_bytes,
            )
            connection = ACPConnection(
                transport,
                max_message_bytes=max_message_bytes,
                request_timeout=request_timeout,
            )
            client = cls(
                connection,
                fs_handler=fs_handler,
                terminal_handler=terminal_handler,
                permission_handler=permission_handler,
                client_info=client_info,
            )
            async with cls._run_client_session(client, connection) as active_client:
                yield active_client
        finally:
            with anyio.CancelScope(shield=True):
                await cls._terminate_subprocess(process)

    @classmethod
    @asynccontextmanager
    async def from_websocket(
        cls,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        token_provider: TokenProvider | None = None,
        header_name: str = DEFAULT_AUTH_HEADER_NAME,
        token_prefix: str = BEARER_TOKEN_PREFIX,
        fs_handler: "FilesystemHandler | None" = None,
        terminal_handler: "TerminalHandler | None" = None,
        permission_handler: PermissionHandler | None = None,
        client_info: Mapping[str, str] | None = None,
        max_message_bytes: int = DEFAULT_ACP_MAX_MESSAGE_BYTES,
        request_timeout: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
        connect_fn: Callable[..., Any] | None = None,
    ) -> AsyncIterator["ACPClient"]:
        """Connect to a remote ACP agent over WebSocket.

        Lazily imports `websockets` when `connect_fn` is `None`, raising
        `MissingDependencyError(package="websockets", extra="acp")` if the
        optional `acp` extra is not installed.

        Args:
            url: WebSocket endpoint URL (`ws://` or `wss://`).
            headers: Optional extra HTTP handshake headers.
            token_provider: Optional sync or async callable returning a bearer token.
            header_name: HTTP header name for the resolved token (defaults to `"Authorization"`).
            token_prefix: Prefix prepended to the resolved token (defaults to `"Bearer "`).
            fs_handler: Optional client-side filesystem handler.
            terminal_handler: Optional client-side terminal handler.
            permission_handler: Optional async permission request handler.
            client_info: Optional client implementation metadata.
            max_message_bytes: Maximum accepted WebSocket frame size in bytes.
            request_timeout: Timeout in seconds for requests other than `prompt`.
            connect_fn: Optional custom connector callable for testing or custom transports.

        Yields:
            Connected `ACPClient` instance.
        """
        closed_exc_types: tuple[type[BaseException], ...] = ()
        if connect_fn is None:
            connector, closed_exc_cls, _, _ = _load_websockets_client()
            closed_exc_types = (closed_exc_cls,)
        else:
            connector = connect_fn

        merged_headers = await _resolve_headers(
            headers=headers,
            token_provider=token_provider,
            header_name=header_name,
            token_prefix=token_prefix,
        )

        ws_handle = connector(url, additional_headers=merged_headers, max_size=max_message_bytes)
        async with contextlib.AsyncExitStack() as stack:
            if hasattr(ws_handle, "__aenter__"):
                ws = await stack.enter_async_context(ws_handle)
            else:
                ws = await ws_handle if inspect.isawaitable(ws_handle) else ws_handle
            transport = _ClientWebSocketACPTransport(
                ws,
                closed_exc_types=closed_exc_types,
            )
            connection = ACPConnection(
                transport,
                max_message_bytes=max_message_bytes,
                request_timeout=request_timeout,
            )
            client = cls(
                connection,
                fs_handler=fs_handler,
                terminal_handler=terminal_handler,
                permission_handler=permission_handler,
                client_info=client_info,
            )
            async with cls._run_client_session(client, connection) as active_client:
                yield active_client

    async def initialize(self, *, protocol_version: int = ACP_PROTOCOL_VERSION) -> dict[str, Any]:
        """Perform the ACP `initialize` handshake and advertise configured client capabilities.

        Args:
            protocol_version: Requested ACP integer protocol version (defaults to `1`).

        Returns:
            Decoded `InitializeResult` dictionary returned by the agent.
        """
        capabilities: dict[str, Any] = {}
        if self._fs_handler is not None:
            capabilities["fs"] = {
                "readTextFile": True,
                "writeTextFile": bool(getattr(self._fs_handler, "allow_write", True)),
            }
        if self._terminal_handler is not None:
            capabilities["terminal"] = True
        params: dict[str, Any] = {
            "protocolVersion": protocol_version,
            "clientCapabilities": capabilities,
            "clientInfo": dict(self._client_info),
        }
        result = await self._connection.send_request("initialize", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def new_session(
        self,
        cwd: str,
        *,
        mcp_servers: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Create a new ACP session via `session/new`.

        Args:
            cwd: Workspace working directory associated with the session.
            mcp_servers: Optional sequence of ACP `MCPServerSpec` dictionaries.

        Returns:
            Decoded `SessionNewResult` dictionary.
        """
        params: dict[str, Any] = {
            "cwd": cwd,
            "mcpServers": [dict(server) for server in mcp_servers],
        }
        result = await self._connection.send_request("session/new", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def load_session(
        self,
        session_id: str,
        cwd: str,
        *,
        mcp_servers: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Load an existing persisted ACP session via `session/load`.

        Args:
            session_id: Identifier of the session to load.
            cwd: Workspace working directory for the loaded session.
            mcp_servers: Optional sequence of ACP `MCPServerSpec` dictionaries.

        Returns:
            Decoded `session/load` result dictionary.
        """
        params: dict[str, Any] = {
            "sessionId": session_id,
            "cwd": cwd,
            "mcpServers": [dict(server) for server in mcp_servers],
        }
        result = await self._connection.send_request("session/load", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        *,
        mcp_servers: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Resume an existing ACP session without history replay via `session/resume`.

        Args:
            session_id: Identifier of the session to resume.
            cwd: Workspace working directory for the resumed session.
            mcp_servers: Optional sequence of ACP `MCPServerSpec` dictionaries.

        Returns:
            Decoded `session/resume` result dictionary.
        """
        params: dict[str, Any] = {"sessionId": session_id, "cwd": cwd}
        if mcp_servers:
            params["mcpServers"] = [dict(server) for server in mcp_servers]
        result = await self._connection.send_request("session/resume", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def list_sessions(
        self,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List persisted ACP sessions via `session/list`.

        Args:
            cwd: Optional workspace directory filter.
            cursor: Optional opaque pagination cursor.

        Returns:
            Decoded `SessionListResult` dictionary.
        """
        params: dict[str, Any] = {}
        if cwd is not None:
            params["cwd"] = cwd
        if cursor is not None:
            params["cursor"] = cursor
        result = await self._connection.send_request("session/list", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        *,
        mcp_servers: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Fork an existing ACP session into a new session via `session/fork`.

        Args:
            session_id: Identifier of the source session to fork.
            cwd: Workspace working directory for the forked session.
            mcp_servers: Optional sequence of ACP `MCPServerSpec` dictionaries.

        Returns:
            Decoded `SessionNewResult` dictionary for the forked session.
        """
        params: dict[str, Any] = {"sessionId": session_id, "cwd": cwd}
        if mcp_servers:
            params["mcpServers"] = [dict(server) for server in mcp_servers]
        result = await self._connection.send_request("session/fork", params)
        return dict(result) if isinstance(result, Mapping) else {}

    async def close_session(self, session_id: str) -> dict[str, Any]:
        """Close and delete an ACP session via `session/close`.

        Args:
            session_id: Identifier of the session to close.

        Returns:
            Decoded `session/close` result dictionary.
        """
        result = await self._connection.send_request("session/close", {"sessionId": session_id})
        return dict(result) if isinstance(result, Mapping) else {}

    async def prompt(
        self,
        session_id: str,
        prompt: Sequence[Mapping[str, Any]] | str,
        *,
        on_update: SessionUpdateHandler | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a user prompt via `session/prompt` and optionally stream `session/update` events.

        When `on_update` is provided, it receives each `update` dictionary emitted
        in `session/update` notifications for `session_id` while the prompt turn
        is in flight. The listener is always unregistered when the call finishes,
        fails, or is cancelled.

        A turn runs for as long as the agent needs, so the connection's request
        timeout does not apply here. When `timeout` expires or the caller is
        cancelled, a `session/cancel` notification is sent so the agent stops
        the turn.

        Args:
            session_id: Identifier of the target ACP session.
            prompt: Plain text string or sequence of ACP `ContentBlock` dictionaries.
            on_update: Optional sync or async callback invoked for each `session/update`.
            timeout: Optional deadline in seconds for the whole turn. `None` waits
                until the agent responds or the connection closes.

        Returns:
            Decoded `SessionPromptResult` dictionary (including `stopReason`).

        Raises:
            TimeoutError: If `timeout` is set and the turn does not finish in time.
        """
        blocks: list[dict[str, Any]] = (
            [{"type": "text", "text": prompt}] if isinstance(prompt, str) else [dict(block) for block in prompt]
        )
        if on_update is not None:
            self._update_listeners.setdefault(session_id, []).append(on_update)
        try:
            result = await self._connection.send_request(
                "session/prompt",
                {"sessionId": session_id, "prompt": blocks},
                timeout=math.inf if timeout is None else timeout,
            )
            return dict(result) if isinstance(result, Mapping) else {}
        except (TimeoutError, anyio.get_cancelled_exc_class()):
            await self._cancel_abandoned_prompt(session_id)
            raise
        finally:
            if on_update is not None:
                listeners = self._update_listeners.get(session_id)
                if listeners is not None:
                    with contextlib.suppress(ValueError):
                        listeners.remove(on_update)
                    if not listeners:
                        self._update_listeners.pop(session_id, None)

    async def cancel(self, session_id: str) -> None:
        """Send a `session/cancel` notification to cancel the active turn for `session_id`.

        Args:
            session_id: Identifier of the session whose active turn should be cancelled.
        """
        await self._connection.send_notification("session/cancel", {"sessionId": session_id})

    async def set_mode(self, session_id: str, mode_id: str) -> dict[str, Any]:
        """Switch the active mode for a session via `session/set_mode`.

        Args:
            session_id: Identifier of the target session.
            mode_id: Identifier of the mode to activate.

        Returns:
            Decoded `session/set_mode` result dictionary.
        """
        result = await self._connection.send_request(
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
        )
        return dict(result) if isinstance(result, Mapping) else {}

    async def set_config_option(self, session_id: str, config_id: str, value: str) -> dict[str, Any]:
        """Update a session configuration option via `session/set_config_option`.

        Args:
            session_id: Identifier of the target session.
            config_id: Identifier of the configuration option to update.
            value: New value to assign to the configuration option.

        Returns:
            Decoded `session/set_config_option` result dictionary.
        """
        result = await self._connection.send_request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
        )
        return dict(result) if isinstance(result, Mapping) else {}

    async def _cancel_abandoned_prompt(self, session_id: str) -> None:
        """Send a best-effort `session/cancel` after the caller stops waiting on a prompt."""
        with (
            anyio.CancelScope(shield=True),
            anyio.move_on_after(_CANCEL_NOTIFY_GRACE_SECONDS),
            contextlib.suppress(Exception),
        ):
            await self.cancel(session_id)

    async def _handle_notification(
        self,
        method: str,
        params: dict[str, Any],
        connection: ACPConnection,
    ) -> None:
        del connection
        if method != "session/update":
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            return
        listeners = tuple(self._update_listeners.get(session_id, ()))
        if not listeners:
            return
        raw_update = params.get("update")
        update_payload: dict[str, Any] = raw_update if isinstance(raw_update, dict) else params
        for listener in listeners:
            res = listener(update_payload)
            if inspect.isawaitable(res):
                await res

    async def _handle_request(
        self,
        method: str,
        params: dict[str, Any],
        connection: ACPConnection,
    ) -> dict[str, Any]:
        del connection
        if method == "fs/read_text_file":
            return await self._dispatch_fs_read(params)
        if method == "fs/write_text_file":
            return await self._dispatch_fs_write(params)
        if method.startswith("terminal/"):
            return await self._dispatch_terminal(method, params)
        if method == "session/request_permission":
            return await self._dispatch_permission(params)
        raise ACPError(METHOD_NOT_FOUND, f"Method not found: {method}")

    async def _dispatch_fs_read(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._fs_handler is None:
            raise ACPError(METHOD_NOT_FOUND, "Method not found: filesystem handler disabled")
        path = self._require_str_param(params, "path")
        line = self._optional_int_param(params, "line")
        limit = self._optional_int_param(params, "limit")
        try:
            content = await self._fs_handler.read_text_file(path, line=line, limit=limit)
        except (PermissionError, ValueError) as exc:
            raise ACPError(INVALID_PARAMS, str(exc)) from exc
        except FileNotFoundError as exc:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, str(exc)) from exc
        except OSError as exc:
            raise ACPError(INVALID_PARAMS, str(exc)) from exc
        return {"content": content}

    async def _dispatch_fs_write(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._fs_handler is None:
            raise ACPError(METHOD_NOT_FOUND, "Method not found: filesystem handler disabled")
        path = self._require_str_param(params, "path")
        content = params.get("content")
        if not isinstance(content, str):
            raise ACPError(INVALID_PARAMS, "Missing or invalid 'content' parameter")
        try:
            await self._fs_handler.write_text_file(path, content)
        except (PermissionError, ValueError, OSError) as exc:
            raise ACPError(INVALID_PARAMS, str(exc)) from exc
        return {}

    async def _dispatch_terminal(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._terminal_handler is None:
            raise ACPError(METHOD_NOT_FOUND, "Method not found: terminal handler disabled")
        try:
            if method == "terminal/create":
                command = self._require_str_param(params, "command")
                args = self._normalize_terminal_args(params.get("args"))
                cwd = self._optional_str_param(params, "cwd")
                env = self._normalize_terminal_env(params.get("env"))
                output_byte_limit = self._optional_int_param(params, "outputByteLimit")
                terminal_id = await self._terminal_handler.create(
                    command,
                    args=args,
                    cwd=cwd,
                    env=env,
                    output_byte_limit=output_byte_limit,
                )
                return {"terminalId": terminal_id}
            if method == "terminal/output":
                terminal_id = self._require_str_param(params, "terminalId")
                res = await self._terminal_handler.output(terminal_id)
                payload: dict[str, Any] = {
                    "output": res.output,
                    "truncated": res.truncated,
                }
                if res.exit_code is not None or res.signal is not None:
                    payload["exitStatus"] = {
                        "exitCode": res.exit_code,
                        "signal": res.signal,
                    }
                return payload
            if method == "terminal/wait_for_exit":
                terminal_id = self._require_str_param(params, "terminalId")
                exit_res = await self._terminal_handler.wait_for_exit(terminal_id)
                return {
                    "exitCode": exit_res.exit_code,
                    "signal": exit_res.signal,
                }
            if method == "terminal/kill":
                terminal_id = self._require_str_param(params, "terminalId")
                await self._terminal_handler.kill(terminal_id)
                return {}
            if method == "terminal/release":
                terminal_id = self._require_str_param(params, "terminalId")
                await self._terminal_handler.release(terminal_id)
                return {}
        except (ValueError, RuntimeError, OSError) as exc:
            raise ACPError(INVALID_PARAMS, str(exc)) from exc
        except KeyError as exc:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, str(exc)) from exc
        raise ACPError(METHOD_NOT_FOUND, f"Method not found: {method}")

    async def _dispatch_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._permission_handler is None:
            return {"outcome": {"outcome": "cancelled"}}
        return await self._permission_handler(params)

    @staticmethod
    def _require_str_param(params: dict[str, Any], key: str) -> str:
        value = params.get(key)
        if not isinstance(value, str) or not value:
            raise ACPError(INVALID_PARAMS, f"Missing or invalid {key!r} parameter")
        return value

    @staticmethod
    def _optional_int_param(params: dict[str, Any], key: str) -> int | None:
        value = params.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ACPError(INVALID_PARAMS, f"Parameter {key!r} must be an integer")
        return value

    @staticmethod
    def _optional_str_param(params: dict[str, Any], key: str) -> str | None:
        value = params.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ACPError(INVALID_PARAMS, f"Parameter {key!r} must be a string")
        return value

    @staticmethod
    def _normalize_terminal_env(raw_env: Any) -> dict[str, str] | None:
        if raw_env is None:
            return None
        if isinstance(raw_env, Mapping):
            normalized: dict[str, str] = {}
            for key, value in raw_env.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ACPError(INVALID_PARAMS, "Terminal 'env' mapping keys and values must be strings")
                normalized[key] = value
            return normalized
        if isinstance(raw_env, list):
            normalized = {}
            for entry in raw_env:
                if not isinstance(entry, Mapping):
                    raise ACPError(INVALID_PARAMS, "Terminal 'env' entries must be objects with 'name' and 'value'")
                name = entry.get("name")
                value = entry.get("value")
                if not isinstance(name, str) or not isinstance(value, str):
                    raise ACPError(INVALID_PARAMS, "Terminal 'env' entries require string 'name' and 'value'")
                normalized[name] = value
            return normalized
        raise ACPError(INVALID_PARAMS, "Terminal 'env' must be a list of {name, value} objects or a string mapping")

    @staticmethod
    def _normalize_terminal_args(raw_args: Any) -> tuple[str, ...]:
        if raw_args is None:
            return ()
        if not isinstance(raw_args, list) or not all(isinstance(item, str) for item in raw_args):
            raise ACPError(INVALID_PARAMS, "Terminal 'args' must be a list of strings")
        return tuple(raw_args)

    @staticmethod
    async def _terminate_subprocess(process: "Process") -> None:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            with anyio.move_on_after(_SUBPROCESS_GRACE_SECONDS):
                await process.wait()
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        with contextlib.suppress(Exception):
            await process.aclose()

    @staticmethod
    @asynccontextmanager
    async def _run_client_session(client: "ACPClient", connection: ACPConnection) -> AsyncIterator["ACPClient"]:
        runner = asyncio.get_running_loop().create_task(connection.run())
        try:
            yield client
        finally:
            with anyio.CancelScope(shield=True):
                await client.aclose()
                if not runner.done():
                    runner.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runner

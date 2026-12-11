"""Subprocess stdio outbound MCP client transport with fail-closed command and framing policies."""

import asyncio
import contextlib
import inspect
import logging
import math
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard
from uuid import uuid4

import anyio
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.core.exceptions import BridgeMessageTooLargeError
from litestar_mcp.core.jsonrpc import METHOD_NOT_FOUND, JSONRPCError, error_response
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.bridge import DEFAULT_MAX_STDIN_MESSAGE_SIZE
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from typing_extensions import Self

__all__ = (
    "StdioClientTransport",
    "StdioServerCommandPolicy",
    "validate_stdio_command",
)

_logger = logging.getLogger(__name__)
_DEFAULT_CLIENT_INFO = {"name": "litestar-mcp-client", "version": __version__}
_READ_CHUNK_BYTES = 65536
_STDERR_TAIL_MAX_BYTES = 8192
_TERMINATE_GRACE_SECONDS = 1.0
_CRASH_DIAGNOSTIC_WAIT_SECONDS = 0.05
_MAX_METHOD_REFLECTION_LEN = 128
_BLOCKED_EXPLICIT_ENV_KEYS = frozenset(
    {
        "PATH",
        "IFS",
        "BASH_ENV",
        "ENV",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
        "CLASSPATH",
    }
)
_BLOCKED_EXPLICIT_ENV_PREFIXES = ("LD_", "DYLD_")


def _validate_positive_finite_seconds(value: "Any", field_name: "str") -> "None":
    """Validate that a timeout value is a positive finite number and not a boolean."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{field_name} must be a positive finite number of seconds"
        raise ValueError(msg)


def _validate_env_key(key: "Any", *, source: "str") -> "str":
    """Validate an environment variable name for type, non-emptiness, and absence of NUL or equals."""
    if not isinstance(key, str):
        msg = f"{source} keys must be strings, got {type(key).__name__}"
        raise TypeError(msg)
    if not key or "\x00" in key or "=" in key:
        msg = f"Invalid environment variable name in {source}: {key!r}"
        raise ValueError(msg)
    return key


class StdioServerCommandPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Fail-closed policy governing local MCP subprocess execution."""

    allowed_commands: tuple[str, ...] = ()
    """Allowed executable basenames or exact absolute paths."""
    require_allowlist: bool = True
    """Require `allowed_commands` to be non-empty and match the target command."""
    allowed_env_keys: tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
    """Host environment variable names inherited by the child subprocess."""
    max_frame_bytes: int = DEFAULT_MAX_STDIN_MESSAGE_SIZE
    """Maximum byte length accepted for a single newline-delimited JSON-RPC line."""
    request_timeout: float = 60.0
    """Positive finite timeout in seconds for one JSON-RPC request."""
    shutdown_timeout: float = 5.0
    """Positive finite timeout in seconds before force-killing the subprocess on close."""

    def __post_init__(self) -> "None":
        """Validate frame limits, timeouts, and environment allowlist keys on construction."""
        raw_commands: Any = self.allowed_commands
        if isinstance(raw_commands, (str, bytes)):
            msg = "allowed_commands must be a sequence of strings, not a bare str or bytes"
            raise TypeError(msg)
        raw_env_keys: Any = self.allowed_env_keys
        if isinstance(raw_env_keys, (str, bytes)):
            msg = "allowed_env_keys must be a sequence of strings, not a bare str or bytes"
            raise TypeError(msg)
        raw_max: Any = self.max_frame_bytes
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max <= 0:
            msg = "max_frame_bytes must be a positive integer"
            raise ValueError(msg)
        _validate_positive_finite_seconds(self.request_timeout, "request_timeout")
        _validate_positive_finite_seconds(self.shutdown_timeout, "shutdown_timeout")
        for key in self.allowed_env_keys:
            _validate_env_key(key, source="allowed_env_keys")


def _validate_no_control_breaks(value: "str", *, label: "str") -> "None":
    """Reject NUL bytes and CR/LF line breaks in command or argument strings."""
    if "\x00" in value or "\r" in value or "\n" in value:
        msg = f"{label} must not contain NUL bytes or newline characters"
        raise ValueError(msg)


def validate_stdio_command(
    command: "str",
    args: "Sequence[str]" = (),
    *,
    policy: "StdioServerCommandPolicy | None" = None,
) -> "tuple[str, tuple[str, ...]]":
    """Validate a local stdio MCP server command and arguments against `StdioServerCommandPolicy`.

    Fails closed by rejecting empty or whitespace commands, NUL bytes, CR/LF newlines in the
    command or any argument, relative paths containing path separators, `.` or `..` path
    components, and commands missing from a required allowlist. When `command` contains a path
    separator, allowlist membership requires an exact match against `policy.allowed_commands`
    rather than matching by executable basename.

    Args:
        command: Executable name or exact absolute path to run via `create_subprocess_exec`.
        args: Sequence of command-line arguments passed directly without shell interpolation.
        policy: Optional `StdioServerCommandPolicy`; defaults to fail-closed `StdioServerCommandPolicy()`.

    Returns:
        Tuple of `(validated_command, validated_args_tuple)`.

    Raises:
        TypeError: If `policy` is not a `StdioServerCommandPolicy`, `args` is a bare `str`/`bytes`,
            or any argument is not a `str`.
        ValueError: If `command` or `args` violate syntax, traversal, or allowlist rules.
    """
    raw_policy: Any = policy
    if raw_policy is not None and not isinstance(raw_policy, StdioServerCommandPolicy):
        msg = f"policy must be a StdioServerCommandPolicy instance, got {type(raw_policy).__name__}"
        raise TypeError(msg)
    effective_policy = policy if policy is not None else StdioServerCommandPolicy()

    raw_command: Any = command
    if not isinstance(raw_command, str) or not raw_command.strip():
        msg = "Stdio command must be a non-empty string"
        raise ValueError(msg)
    if command != command.strip():
        msg = "Stdio command must not have leading or trailing whitespace"
        raise ValueError(msg)
    _validate_no_control_breaks(command, label="Stdio command")

    has_posix_sep = "/" in command
    has_win_sep = "\\" in command
    has_sep = has_posix_sep or has_win_sep
    if has_win_sep and os.sep != "\\":
        msg = f"Stdio command {command!r} contains disallowed backslash path separator"
        raise ValueError(msg)

    parts = command.replace("\\", "/").split("/")
    if ".." in parts or "." in parts:
        msg = f"Stdio command {command!r} must not contain '.' or '..' path components"
        raise ValueError(msg)
    if has_sep:
        if not Path(command).is_absolute():
            msg = f"Stdio command {command!r} must be a bare executable name or an absolute path"
            raise ValueError(msg)
        if not parts[-1]:
            msg = f"Stdio command {command!r} must name an executable, not a directory"
            raise ValueError(msg)

    raw_args: Any = args
    if isinstance(raw_args, (str, bytes)):
        msg = "args must be a sequence of strings, not a bare str or bytes"
        raise TypeError(msg)
    validated_args: list[str] = []
    for index, raw_arg in enumerate(args):
        arg_val: Any = raw_arg
        if not isinstance(arg_val, str):
            msg = f"Stdio argument at index {index} must be a str, got {type(arg_val).__name__}"
            raise TypeError(msg)
        _validate_no_control_breaks(raw_arg, label=f"Stdio argument {index}")
        validated_args.append(raw_arg)

    allowlist = frozenset(
        entry for entry in effective_policy.allowed_commands if isinstance(entry, str) and entry.strip()
    )
    if effective_policy.require_allowlist and not allowlist:
        msg = "Stdio command rejected because allowed_commands is empty under fail-closed policy"
        raise ValueError(msg)
    if allowlist and command not in allowlist:
        msg = f"Stdio command {command!r} is not permitted by allowed_commands"
        raise ValueError(msg)

    return command, tuple(validated_args)


def _validate_cwd(cwd: "str | Path | None") -> "str | None":
    """Validate optional subprocess working directory for type, non-emptiness, and NUL bytes."""
    if cwd is None:
        return None
    raw_cwd: Any = cwd
    if not isinstance(raw_cwd, (str, Path)):
        msg = f"cwd must be a str, Path, or None, got {type(raw_cwd).__name__}"
        raise TypeError(msg)
    cwd_str = os.fspath(cwd)
    if not cwd_str.strip():
        msg = "cwd must not be empty"
        raise ValueError(msg)
    if "\x00" in cwd_str:
        msg = "cwd must not contain NUL bytes"
        raise ValueError(msg)
    return cwd_str


def _is_blocked_explicit_env_key(key: "str") -> "bool":
    """Return `True` when `key` is a dangerous path, loader, or interpreter startup variable."""
    upper = key.upper()
    return upper in _BLOCKED_EXPLICIT_ENV_KEYS or upper.startswith(_BLOCKED_EXPLICIT_ENV_PREFIXES)


def _validate_explicit_env(env: "Mapping[str, str] | None") -> "dict[str, str]":
    """Validate and copy caller-supplied environment overrides, rejecting NUL bytes and unsafe keys."""
    if env is None:
        return {}
    raw_env: Any = env
    if not isinstance(raw_env, Mapping):
        msg = f"env must be a mapping of string keys and values, got {type(raw_env).__name__}"
        raise TypeError(msg)
    validated: dict[str, str] = {}
    for raw_key, raw_value in env.items():
        key = _validate_env_key(raw_key, source="env")
        if _is_blocked_explicit_env_key(key):
            msg = f"Environment variable {key!r} is not permitted in explicit stdio env overrides"
            raise ValueError(msg)
        value_check: Any = raw_value
        if not isinstance(value_check, str):
            msg = f"Environment variable {key!r} value must be a str, got {type(value_check).__name__}"
            raise TypeError(msg)
        if "\x00" in raw_value:
            msg = f"Environment variable {key!r} value must not contain NUL bytes"
            raise ValueError(msg)
        validated[key] = raw_value
    return validated


def _is_trackable_id(value: "Any") -> "TypeGuard[str | int]":
    """Return `True` when `value` is a hashable JSON-RPC request identifier."""
    return isinstance(value, (str, int)) and not isinstance(value, bool)


class StdioClientTransport(BaseMCPClientTransport):
    """Subprocess JSON-RPC 2.0 MCP client over newline-delimited stdin and stdout."""

    command: str
    """Validated executable name or exact absolute path spawned for the MCP server."""
    args: tuple[str, ...]
    """Validated command-line arguments passed to the subprocess without shell expansion."""
    policy: StdioServerCommandPolicy
    """Active fail-closed execution, environment, framing, and timeout policy."""

    def __init__(
        self,
        command: "str",
        args: "Sequence[str]" = (),
        *,
        env: "Mapping[str, str] | None" = None,
        cwd: "str | Path | None" = None,
        policy: "StdioServerCommandPolicy | None" = None,
        client_info: "Mapping[str, str] | None" = None,
        capabilities: "Mapping[str, Any] | None" = None,
        protocol_version: "str" = "2025-11-25",
        notification_handler: "Callable[[dict[str, Any]], Awaitable[None] | None] | None" = None,
    ) -> "None":
        """Initialize `StdioClientTransport` after fail-closed command, env, and `cwd` validation.

        Args:
            command: Executable name or exact absolute path for `asyncio.create_subprocess_exec`.
            args: Optional sequence of command-line arguments passed directly to the child process.
            env: Optional explicit environment variables overlaid onto policy-filtered host env.
            cwd: Optional working directory for the child subprocess.
            policy: Optional `StdioServerCommandPolicy`; defaults to fail-closed `StdioServerCommandPolicy()`.
            client_info: Optional `clientInfo` metadata sent in the MCP `initialize` request.
            capabilities: Optional client capabilities advertised during MCP `initialize`.
            protocol_version: MCP protocol version proposed during `initialize` (`"2025-11-25"` default).
            notification_handler: Optional sync or async callback invoked for server notifications.

        Raises:
            TypeError: If `policy`, `env`, `cwd`, `args`, or `notification_handler` has an invalid type.
            ValueError: If `command`, `args`, `env`, `cwd`, or `protocol_version` fails validation.
        """
        raw_policy: Any = policy
        if raw_policy is not None and not isinstance(raw_policy, StdioServerCommandPolicy):
            msg = f"policy must be a StdioServerCommandPolicy instance, got {type(raw_policy).__name__}"
            raise TypeError(msg)
        effective_policy = policy if policy is not None else StdioServerCommandPolicy()
        validated_command, validated_args = validate_stdio_command(command, args, policy=effective_policy)
        validated_cwd = _validate_cwd(cwd)
        validated_env = _validate_explicit_env(env)
        raw_version: Any = protocol_version
        if not isinstance(raw_version, str) or not raw_version.strip():
            msg = "protocol_version must be a non-empty string"
            raise ValueError(msg)
        raw_handler: Any = notification_handler
        if raw_handler is not None and not callable(raw_handler):
            msg = f"notification_handler must be callable when provided, got {type(raw_handler).__name__}"
            raise TypeError(msg)

        super().__init__(protocol_version=protocol_version)
        self.command = validated_command
        self.args = validated_args
        self.policy = effective_policy
        self._explicit_env = validated_env
        self._cwd = validated_cwd
        self._client_info: dict[str, str] = dict(client_info) if client_info is not None else dict(_DEFAULT_CLIENT_INFO)
        self._capabilities: dict[str, Any] = dict(capabilities) if capabilities is not None else {}
        self._notification_handler = notification_handler
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._notification_tasks: set[asyncio.Task[None]] = set()
        self._pending: dict[str | int, asyncio.Future[dict[str, Any]]] = {}
        self._stderr_tail = bytearray()
        self._terminal_error: BaseException | None = None
        self._closing = False
        self._lifecycle_gen: int = 0
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def __aenter__(self) -> "Self":
        """Spawn the configured MCP subprocess and start stdout/stderr background readers."""
        await self._ensure_started()
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Shut down background tasks and terminate the MCP subprocess cleanly."""
        await self.close()

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Send MCP `initialize`, record server metadata, and emit `notifications/initialized`.

        Args:
            capabilities: Optional client capability overrides merged before the handshake.

        Returns:
            The raw JSON-RPC `result` dictionary returned by the server's `initialize` response.
        """
        if capabilities is not None:
            self._capabilities = dict(capabilities)
        self._discovered_tools = []
        await self._ensure_started()
        result = await self.request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": dict(self._capabilities),
                "clientInfo": dict(self._client_info),
            },
        )
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated.strip():
            self.protocol_version = negotiated
        raw_caps = result.get("capabilities")
        self.server_capabilities = dict(raw_caps) if isinstance(raw_caps, dict) else {}
        raw_info = result.get("serverInfo")
        self.server_info = dict(raw_info) if isinstance(raw_info, dict) else {}
        await self.notify("notifications/initialized")
        return result

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send a JSON-RPC 2.0 request over subprocess stdin and await the correlated response.

        Args:
            method: JSON-RPC 2.0 method name.
            params: Optional JSON object parameters.

        Returns:
            The decoded JSON-RPC `result` dictionary.

        Raises:
            BridgeMessageTooLargeError: If the server emits a frame exceeding `policy.max_frame_bytes`.
            MCPClientError: If the server returns a JSON-RPC error, times out, or exits prematurely.
        """
        process = await self._ensure_started()
        if self._terminal_error is not None:
            raise self._terminal_error
        if process.returncode is not None:
            raise self._build_process_exit_error(process)

        req_id = uuid4().hex
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            message["params"] = dict(params)

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = future
        try:
            await self._write_message(process, message)
            return await asyncio.wait_for(future, timeout=self.policy.request_timeout)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            msg = f"Stdio MCP request {method!r} timed out after {self.policy.request_timeout}s"
            raise MCPClientError(msg) from exc
        finally:
            self._pending.pop(req_id, None)
            if future.done() and not future.cancelled():
                with contextlib.suppress(BaseException):
                    future.exception()

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Send a JSON-RPC 2.0 notification without an `id` field over subprocess stdin.

        Args:
            method: JSON-RPC 2.0 notification method name.
            params: Optional JSON object parameters.

        Raises:
            BridgeMessageTooLargeError: If a previous oversized frame aborted the transport.
            MCPClientError: If the subprocess has exited or stdin write fails.
        """
        process = await self._ensure_started()
        if self._terminal_error is not None:
            raise self._terminal_error
        if process.returncode is not None:
            raise self._build_process_exit_error(process)

        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        await self._write_message(process, message)

    async def close(self) -> "None":
        """Cancel background reader tasks, fail pending futures, and terminate the subprocess cleanly."""
        self._lifecycle_gen += 1
        self._closing = True
        process = self._process
        reader_task = self._reader_task
        stderr_task = self._stderr_task
        notification_tasks = list(self._notification_tasks)
        immediate_terminate = self._terminal_error is not None
        self._process = None
        self._reader_task = None
        self._stderr_task = None
        self._notification_tasks.clear()
        self._terminal_error = None

        with anyio.CancelScope(shield=True):
            try:
                self._fail_pending(MCPClientError("Stdio MCP transport closed before response was received"))
                tasks_to_cancel: list[asyncio.Task[None]] = []
                for task in (reader_task, stderr_task, *notification_tasks):
                    if task is not None and not task.done():
                        task.cancel()
                        tasks_to_cancel.append(task)
                if tasks_to_cancel:
                    await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
                if process is not None:
                    await self._terminate_subprocess(process, immediate_terminate=immediate_terminate)
            finally:
                self._stderr_tail.clear()
                self._closing = False

    def _resolve_executable(self) -> "str":
        """Resolve a bare command name against the host `PATH` before child environment overrides apply."""
        has_sep = os.path.sep in self.command or (os.path.altsep is not None and os.path.altsep in self.command)
        if has_sep:
            return self.command
        resolved = shutil.which(self.command)
        return resolved if resolved is not None else self.command

    def _build_child_env(self) -> "dict[str, str]":
        """Assemble the scrubbed subprocess environment from allowed host keys plus explicit overrides."""
        child_env: dict[str, str] = {}
        for key in self.policy.allowed_env_keys:
            if key in os.environ:
                host_value = os.environ[key]
                if "\x00" not in host_value:
                    child_env[key] = host_value
        child_env.update(self._explicit_env)
        return child_env

    async def _ensure_started(self) -> "asyncio.subprocess.Process":
        """Lazily spawn the subprocess and background stdout/stderr readers once per active lifecycle."""
        if self._terminal_error is not None:
            raise self._terminal_error
        existing = self._process
        if existing is not None:
            return existing
        async with self._start_lock:
            if self._terminal_error is not None:
                raise self._terminal_error
            current = self._process
            if current is not None:
                return current
            if self._closing:
                msg = f"Stdio MCP transport is closing while starting {self.command!r}"
                raise MCPClientError(msg)
            gen = self._lifecycle_gen
            executable = self._resolve_executable()
            child_env = self._build_child_env()
            try:
                process = await asyncio.create_subprocess_exec(
                    executable,
                    *self.args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=child_env,
                    cwd=self._cwd,
                )
            except OSError as exc:
                msg = f"Failed to start stdio MCP server {self.command!r}: {exc}"
                raise MCPClientError(msg) from exc
            if self._lifecycle_gen != gen or self._closing:
                with anyio.CancelScope(shield=True):
                    await self._terminate_subprocess(process, immediate_terminate=True)
                msg = f"Stdio MCP transport closed while starting {self.command!r}"
                raise MCPClientError(msg)
            if process.stdin is None or process.stdout is None or process.stderr is None:
                with anyio.CancelScope(shield=True):
                    await self._terminate_subprocess(process, immediate_terminate=True)
                msg = f"Stdio MCP server {self.command!r} did not expose stdin, stdout, and stderr pipes"
                raise MCPClientError(msg)
            self._stderr_tail.clear()
            self._process = process
            self._stderr_task = asyncio.create_task(self._drain_stderr(process.stderr))
            self._reader_task = asyncio.create_task(self._read_stdout(process, process.stdout))
            return process

    async def _write_message(self, process: "asyncio.subprocess.Process", message: "dict[str, Any]") -> "None":
        """Serialize `message` as a single JSON line and write it to `process.stdin` under a lock."""
        stdin = process.stdin
        if stdin is None or stdin.is_closing():
            if self._terminal_error is not None:
                raise self._terminal_error
            raise self._build_process_exit_error(process)
        frame = encode_json(message) + b"\n"
        async with self._write_lock:
            if stdin.is_closing():
                if self._terminal_error is not None:
                    raise self._terminal_error
                raise self._build_process_exit_error(process)
            try:
                stdin.write(frame)
                await stdin.drain()
            except OSError as exc:
                if self._terminal_error is not None:
                    raise self._terminal_error from exc
                raise self._build_process_exit_error(process, cause=exc) from exc

    async def _drain_stderr(self, stderr: "asyncio.StreamReader") -> "None":
        """Continuously drain child stderr into a bounded 8 KiB tail ring buffer."""
        try:
            while True:
                chunk = await stderr.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                if len(chunk) >= _STDERR_TAIL_MAX_BYTES:
                    self._stderr_tail[:] = chunk[-_STDERR_TAIL_MAX_BYTES:]
                else:
                    self._stderr_tail.extend(chunk)
                    overflow = len(self._stderr_tail) - _STDERR_TAIL_MAX_BYTES
                    if overflow > 0:
                        del self._stderr_tail[:overflow]
                text = chunk.decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    _logger.debug("MCP stdio server stderr (%s): %s", self.command, text)
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            _logger.debug("MCP stdio stderr drain stopped (%s): %s", self.command, exc)

    async def _read_stdout(
        self,
        process: "asyncio.subprocess.Process",
        stdout: "asyncio.StreamReader",
    ) -> "None":
        """Incrementally read bounded newline-delimited JSON-RPC frames from child stdout."""
        buf = bytearray()
        max_frame = self.policy.max_frame_bytes
        try:
            while True:
                chunk = await stdout.read(_READ_CHUNK_BYTES)
                if not chunk:
                    if buf:
                        if len(buf) > max_frame:
                            await self._abort_oversized_frame(process, max_frame)
                            return
                        await self._handle_raw_line(process, bytes(buf))
                        buf.clear()
                    break
                buf.extend(chunk)
                while True:
                    newline_idx = buf.find(b"\n")
                    if newline_idx == -1:
                        break
                    if newline_idx > max_frame:
                        await self._abort_oversized_frame(process, max_frame)
                        return
                    line = bytes(buf[:newline_idx])
                    del buf[: newline_idx + 1]
                    await self._handle_raw_line(process, line)
                if len(buf) > max_frame:
                    await self._abort_oversized_frame(process, max_frame)
                    return
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            if not self._closing:
                error = self._build_process_exit_error(process, cause=exc)
                self._terminal_error = error
                self._fail_pending(error)
            return

        if not self._closing and self._terminal_error is None:
            await self._await_crash_diagnostics(process)
            error = self._build_process_exit_error(process)
            self._terminal_error = error
            self._fail_pending(error)

    async def _await_crash_diagnostics(self, process: "asyncio.subprocess.Process") -> "None":
        """Briefly allow stderr draining and process exit reaping to finish before reporting EOF."""
        stderr_task = self._stderr_task
        if stderr_task is not None and not stderr_task.done():
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(stderr_task), timeout=_CRASH_DIAGNOSTIC_WAIT_SECONDS)
        if process.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=_CRASH_DIAGNOSTIC_WAIT_SECONDS)

    async def _abort_oversized_frame(
        self,
        process: "asyncio.subprocess.Process",
        max_frame: "int",
    ) -> "None":
        """Abort the reader on an oversized frame, fail pending calls, and terminate the child."""
        self._terminal_error = BridgeMessageTooLargeError(max_frame)
        self._fail_pending_with_factory(lambda: BridgeMessageTooLargeError(max_frame))
        await self._terminate_subprocess(process, immediate_terminate=True)

    async def _handle_raw_line(self, process: "asyncio.subprocess.Process", raw_line: "bytes") -> "None":
        """Decode and route a single stdout JSON-RPC message line."""
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            payload = decode_json(stripped)
        except SerializationException:
            _logger.warning("Ignoring malformed JSON line from stdio MCP server %s", self.command)
            return
        if not isinstance(payload, dict):
            _logger.warning("Ignoring non-object JSON payload from stdio MCP server %s", self.command)
            return

        has_method = "method" in payload
        has_id = "id" in payload
        if has_method and not has_id:
            await self._dispatch_notification(payload)
            return
        if has_method and has_id:
            await self._handle_server_request(process, payload)
            return
        if has_id:
            self._handle_response(payload)

    def _handle_response(self, payload: "dict[str, Any]") -> "None":
        """Resolve or reject the pending future matching a JSON-RPC response object."""
        msg_id = payload.get("id")
        if not _is_trackable_id(msg_id):
            return
        future = self._pending.pop(msg_id, None)
        if future is None or future.done():
            return
        if "error" in payload and payload["error"] is not None:
            raw_error = payload["error"]
            if isinstance(raw_error, dict):
                raw_code = raw_error.get("code")
                code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
                message = str(raw_error.get("message", "Unknown MCP JSON-RPC error"))
                future.set_exception(MCPClientError(message, code=code, data=raw_error.get("data")))
            else:
                future.set_exception(MCPClientError(str(raw_error)))
            return
        if "result" not in payload:
            future.set_exception(
                MCPClientError(f"Malformed JSON-RPC response for request {msg_id!r}: missing 'result' and 'error'")
            )
            return
        result = payload["result"]
        if not isinstance(result, dict):
            future.set_exception(
                MCPClientError(
                    f"Expected JSON object result for request {msg_id!r}, got {type(result).__name__}",
                )
            )
            return
        future.set_result(result)

    async def _handle_server_request(
        self,
        process: "asyncio.subprocess.Process",
        payload: "dict[str, Any]",
    ) -> "None":
        """Reply `{}` to server-initiated `ping` requests and `METHOD_NOT_FOUND` to unsupported ones."""
        req_id = payload.get("id")
        method = payload.get("method")
        if method == "ping":
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        else:
            reflected = str(method)[:_MAX_METHOD_REFLECTION_LEN]
            reply = error_response(
                req_id,
                JSONRPCError(code=METHOD_NOT_FOUND, message=f"Method not found: {reflected}"),
            )
        task = asyncio.create_task(self._send_server_reply(process, reply))
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)
        await asyncio.sleep(0)

    async def _send_server_reply(
        self,
        process: "asyncio.subprocess.Process",
        reply: "dict[str, Any]",
    ) -> "None":
        """Write a server-request reply asynchronously so `_read_stdout` never blocks on stdin drain."""
        with contextlib.suppress(MCPClientError, OSError):
            await self._write_message(process, reply)

    async def _dispatch_notification(self, message: "dict[str, Any]") -> "None":
        """Invoke `notification_handler` safely for server-initiated notifications."""
        handler = self._notification_handler
        if handler is None:
            return
        try:
            outcome = handler(message)
            if inspect.isawaitable(outcome):
                task = asyncio.create_task(self._run_async_notification(outcome, message.get("method")))
                self._notification_tasks.add(task)
                task.add_done_callback(self._notification_tasks.discard)
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Notification handler raised while processing %r", message.get("method"))

    async def _run_async_notification(self, outcome: "Awaitable[None]", method: "Any") -> "None":
        """Await an async notification handler while isolating user exceptions from the reader loop."""
        try:
            await outcome
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Async notification handler raised while processing %r", method)

    def _fail_pending(self, error: "BaseException") -> "None":
        """Fail every currently pending request future with a fresh copy of `error`."""
        message = str(error)
        code = error.code if isinstance(error, MCPClientError) else None
        data = error.data if isinstance(error, MCPClientError) else None
        self._fail_pending_with_factory(
            lambda: MCPClientError(message, code=code, data=data) if isinstance(error, MCPClientError) else error,
        )

    def _fail_pending_with_factory(self, factory: "Callable[[], BaseException]") -> "None":
        """Drain and fail all pending request futures using exceptions constructed by `factory`."""
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(factory())

    def _format_stderr_tail(self) -> "str":
        """Decode and trim the bounded 8 KiB stderr tail ring buffer."""
        return bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()

    def _build_process_exit_error(
        self,
        process: "asyncio.subprocess.Process",
        *,
        cause: "BaseException | None" = None,
    ) -> "MCPClientError":
        """Construct an `MCPClientError` carrying process exit status and stderr tail diagnostics."""
        parts = [f"Stdio MCP server {self.command!r} exited unexpectedly"]
        if process.returncode is not None:
            parts.append(f"(exit code {process.returncode})")
        if cause is not None:
            parts.append(f": {cause}")
        stderr_tail = self._format_stderr_tail()
        if stderr_tail:
            parts.append(f" | stderr tail: {stderr_tail}")
        return MCPClientError(" ".join(parts))

    async def _terminate_subprocess(
        self,
        process: "asyncio.subprocess.Process",
        *,
        immediate_terminate: "bool",
    ) -> "None":
        """Close stdin, wait or terminate gracefully, and force-kill if the subprocess stays alive."""
        stdin = process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()

        if not immediate_terminate and process.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=self.policy.shutdown_timeout)

        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            grace_timeout = min(self.policy.shutdown_timeout, _TERMINATE_GRACE_SECONDS)
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=grace_timeout)

        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()

        transport = getattr(process, "_transport", None)
        if transport is not None and hasattr(transport, "close"):
            with contextlib.suppress(OSError, RuntimeError):
                transport.close()
        await asyncio.sleep(0)

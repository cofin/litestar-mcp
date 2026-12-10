"""Client-side filesystem and terminal callback handlers for Agent Client Protocol (ACP)."""

import asyncio
import contextlib
import os
import signal as signal_module
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import anyio
import anyio.lowlevel
import msgspec

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from anyio.abc import Process
    from typing_extensions import Self

__all__ = (
    "FilesystemHandler",
    "SubprocessTerminalHandler",
    "TerminalExitResult",
    "TerminalHandler",
    "TerminalOutputResult",
    "WorkspaceFilesystemHandler",
)

_RELEASE_GRACE_SECONDS = 1.0
_UTF8_CONT_MASK = 0xC0
_UTF8_CONT_VALUE = 0x80


class TerminalOutputResult(msgspec.Struct, kw_only=True):
    """Snapshot of captured output and optional exit status for an ACP terminal."""

    output: str
    """Captured UTF-8 terminal output text."""
    truncated: bool = False
    """Whether captured output was truncated to stay within the byte limit."""
    exit_code: int | None = None
    """Process exit code when the process has terminated, otherwise `None`."""
    signal: str | None = None
    """POSIX signal name if the process terminated due to a signal, otherwise `None`."""


class TerminalExitResult(msgspec.Struct, kw_only=True):
    """Final exit status returned by `terminal/wait_for_exit`."""

    exit_code: int | None = None
    """Process exit code when exited normally, or `None` if terminated by signal."""
    signal: str | None = None
    """POSIX signal name when terminated by signal, otherwise `None`."""


@runtime_checkable
class FilesystemHandler(Protocol):
    """Protocol for client-side ACP `fs/read_text_file` and `fs/write_text_file` callbacks."""

    async def read_text_file(self, path: str, *, line: int | None = None, limit: int | None = None) -> str:
        """Read UTF-8 text from `path`, optionally sliced by 1-based `line` and `limit`.

        Args:
            path: Target file path requested by the ACP agent.
            line: Optional 1-based starting line number.
            limit: Optional maximum number of lines to return.

        Returns:
            UTF-8 file content or requested line slice.
        """
        ...

    async def write_text_file(self, path: str, content: str) -> None:
        """Write UTF-8 `content` to `path`.

        Args:
            path: Target file path requested by the ACP agent.
            content: UTF-8 text content to write.
        """
        ...


@runtime_checkable
class TerminalHandler(Protocol):
    """Protocol for client-side ACP `terminal/*` callbacks."""

    async def create(
        self,
        command: str,
        *,
        args: "Sequence[str]" = (),
        cwd: str | None = None,
        env: "Mapping[str, str] | None" = None,
        output_byte_limit: int | None = None,
    ) -> str:
        """Spawn a command in a managed terminal and return its unique `terminal_id`.

        Args:
            command: Executable name or path.
            args: Command arguments passed without a shell.
            cwd: Optional working directory for the process.
            env: Optional environment variable overrides.
            output_byte_limit: Optional per-terminal output retention cap in bytes.

        Returns:
            Unique terminal identifier string.
        """
        ...

    async def output(self, terminal_id: str) -> TerminalOutputResult:
        """Return the current captured output snapshot and exit status for `terminal_id`.

        Args:
            terminal_id: Identifier returned by `create`.

        Returns:
            Current output buffer and exit status snapshot.
        """
        ...

    async def wait_for_exit(self, terminal_id: str) -> TerminalExitResult:
        """Wait for the terminal process to exit and return its final status.

        Args:
            terminal_id: Identifier returned by `create`.

        Returns:
            Final exit code or terminating signal name.
        """
        ...

    async def kill(self, terminal_id: str) -> None:
        """Forcibly terminate a running terminal process without releasing its handle.

        Args:
            terminal_id: Identifier returned by `create`.
        """
        ...

    async def release(self, terminal_id: str) -> None:
        """Terminate if running and release all resources associated with `terminal_id`.

        Args:
            terminal_id: Identifier returned by `create`.
        """
        ...

    async def aclose(self) -> None:
        """Terminate and release all active terminal processes."""
        ...


class WorkspaceFilesystemHandler:
    """Fail-closed filesystem handler enforcing resolved-path containment inside a workspace root."""

    __slots__ = ("_allow_write", "_max_read_bytes", "_max_write_bytes", "_root")

    def __init__(
        self,
        root: Path | str,
        *,
        max_read_bytes: int = 1024 * 1024,
        max_write_bytes: int = 1024 * 1024,
        allow_write: bool = True,
    ) -> None:
        """Initialize a workspace-confined filesystem handler.

        Args:
            root: Workspace root directory that all resolved paths must remain within.
            max_read_bytes: Maximum readable file size in bytes (defaults to 1 MiB).
            max_write_bytes: Maximum writable payload size in bytes (defaults to 1 MiB).
            allow_write: Whether `write_text_file` is permitted (defaults to `True`).
        """
        if isinstance(max_read_bytes, bool) or max_read_bytes < 0:
            msg = "max_read_bytes must be a non-negative integer"
            raise ValueError(msg)
        if isinstance(max_write_bytes, bool) or max_write_bytes < 0:
            msg = "max_write_bytes must be a non-negative integer"
            raise ValueError(msg)
        self._root = Path(root).resolve()
        self._max_read_bytes = max_read_bytes
        self._max_write_bytes = max_write_bytes
        self._allow_write = allow_write

    @property
    def root(self) -> Path:
        """Resolved canonical root directory confining all file access."""
        return self._root

    @property
    def allow_write(self) -> bool:
        """Whether `write_text_file` operations are allowed."""
        return self._allow_write

    def resolve_path(self, path: str) -> Path:
        """Resolve `path` relative to `root` and verify containment after symlink expansion.

        Args:
            path: Relative or absolute file path to validate.

        Returns:
            Canonical `Path` guaranteed to reside inside `root`.
        """
        if not path or "\x00" in path:
            msg = "Path must be a non-empty string without NUL bytes"
            raise ValueError(msg)
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self._root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._root):
            msg = f"Path {path!r} escapes workspace root"
            raise PermissionError(msg)
        return resolved

    async def read_text_file(self, path: str, *, line: int | None = None, limit: int | None = None) -> str:
        """Read a UTF-8 text file confined to `root`, applying optional 1-based line slicing.

        Args:
            path: Relative or absolute file path within `root`.
            line: Optional 1-based starting line number (must be `>= 1`).
            limit: Optional maximum number of lines to return (must be `>= 0`).

        Returns:
            UTF-8 file content or requested line slice.
        """
        if line is not None and (isinstance(line, bool) or line < 1):
            msg = "line must be >= 1"
            raise ValueError(msg)
        if limit is not None and (isinstance(limit, bool) or limit < 0):
            msg = "limit must be >= 0"
            raise ValueError(msg)
        return await anyio.to_thread.run_sync(self._read_text_file_sync, path, line, limit)

    async def write_text_file(self, path: str, content: str) -> None:
        """Write UTF-8 text to a file confined to `root`.

        Args:
            path: Relative or absolute file path within `root`.
            content: UTF-8 text content to write.
        """
        if not self._allow_write:
            msg = "Filesystem writes are disabled"
            raise PermissionError(msg)
        encoded = content.encode("utf-8")
        if len(encoded) > self._max_write_bytes:
            msg = f"Content size ({len(encoded)} bytes) exceeds maximum writable size of {self._max_write_bytes} bytes"
            raise ValueError(msg)
        await anyio.to_thread.run_sync(self._write_text_file_sync, path, encoded)

    def _read_text_file_sync(self, path: str, line: int | None, limit: int | None) -> str:
        target = self.resolve_path(path)
        size = target.stat().st_size
        if size > self._max_read_bytes:
            msg = f"File {path!r} exceeds maximum readable size of {self._max_read_bytes} bytes"
            raise ValueError(msg)
        raw = target.read_bytes()
        if len(raw) > self._max_read_bytes:
            msg = f"File {path!r} exceeds maximum readable size of {self._max_read_bytes} bytes"
            raise ValueError(msg)
        text = raw.decode("utf-8")
        if line is None and limit is None:
            return text
        lines = text.splitlines(keepends=True)
        start = (line - 1) if line is not None else 0
        if limit is None:
            return "".join(lines[start:])
        return "".join(lines[start : start + limit])

    def _write_text_file_sync(self, path: str, encoded: bytes) -> None:
        target = self.resolve_path(path)
        parent = target.parent.resolve()
        if not parent.is_relative_to(self._root):
            msg = f"Parent directory for {path!r} escapes workspace root"
            raise PermissionError(msg)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.resolve().is_relative_to(self._root):
            msg = f"Path {path!r} escapes workspace root"
            raise PermissionError(msg)
        target.write_bytes(encoded)


class _TerminalProcess:
    """Internal state for a single managed subprocess terminal."""

    __slots__ = ("buffer", "drain_task", "output_byte_limit", "process", "truncated")

    def __init__(self, process: "Process", output_byte_limit: int) -> None:
        self.process = process
        self.output_byte_limit = output_byte_limit
        self.buffer = bytearray()
        self.truncated = False
        self.drain_task: asyncio.Task[None] | None = None


class SubprocessTerminalHandler:
    """Bounded subprocess terminal handler with cwd containment, allowlists, and output caps."""

    __slots__ = (
        "_command_allowlist",
        "_cwd",
        "_env_allowlist",
        "_lock",
        "_max_output_bytes",
        "_max_terminals",
        "_terminals",
    )

    def __init__(
        self,
        cwd: Path | str,
        *,
        max_terminals: int = 8,
        max_output_bytes: int = 512 * 1024,
        env_allowlist: "Sequence[str] | None" = None,
        command_allowlist: "Sequence[str] | None" = None,
    ) -> None:
        """Initialize a bounded subprocess terminal handler.

        Args:
            cwd: Root working directory that all spawned terminals must stay within.
            max_terminals: Maximum number of concurrent active terminals (defaults to `8`).
            max_output_bytes: Maximum retained output bytes per terminal (defaults to 512 KiB).
            env_allowlist: Optional allowlist of environment variable names permitted for both
                inherited and agent-supplied environments.
            command_allowlist: Optional allowlist of executable names/paths permitted in `create`.
        """
        if isinstance(max_terminals, bool) or max_terminals < 1:
            msg = "max_terminals must be >= 1"
            raise ValueError(msg)
        if isinstance(max_output_bytes, bool) or max_output_bytes < 0:
            msg = "max_output_bytes must be >= 0"
            raise ValueError(msg)
        self._cwd = Path(cwd).resolve()
        self._max_terminals = max_terminals
        self._max_output_bytes = max_output_bytes
        self._env_allowlist: frozenset[str] | None = frozenset(env_allowlist) if env_allowlist is not None else None
        self._command_allowlist: frozenset[str] | None = (
            frozenset(command_allowlist) if command_allowlist is not None else None
        )
        self._terminals: dict[str, _TerminalProcess] = {}
        self._lock = anyio.Lock()

    @property
    def cwd(self) -> Path:
        """Resolved canonical root working directory."""
        return self._cwd

    async def __aenter__(self) -> "Self":
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit the async context manager and release all active terminals."""
        await self.aclose()

    async def create(
        self,
        command: str,
        *,
        args: "Sequence[str]" = (),
        cwd: str | None = None,
        env: "Mapping[str, str] | None" = None,
        output_byte_limit: int | None = None,
    ) -> str:
        """Spawn a subprocess without a shell and begin draining its output into a bounded buffer.

        Args:
            command: Executable name or path.
            args: Positional command arguments.
            cwd: Optional working directory confined inside the handler root.
            env: Optional environment variable overrides filtered by `env_allowlist` when set.
            output_byte_limit: Optional output cap in bytes, clamped to `max_output_bytes`.

        Returns:
            Unique terminal identifier string.
        """
        if not command:
            msg = "command must be a non-empty string"
            raise ValueError(msg)
        if self._command_allowlist is not None and command not in self._command_allowlist:
            msg = f"Command {command!r} is not permitted by command_allowlist"
            raise PermissionError(msg)
        if output_byte_limit is not None and (isinstance(output_byte_limit, bool) or output_byte_limit < 0):
            msg = "output_byte_limit must be >= 0"
            raise ValueError(msg)
        resolved_cwd = self._resolve_cwd(cwd)
        effective_limit = (
            self._max_output_bytes if output_byte_limit is None else min(output_byte_limit, self._max_output_bytes)
        )
        proc_env = self._build_env(env)
        async with self._lock:
            if len(self._terminals) >= self._max_terminals:
                msg = f"Maximum active terminals ({self._max_terminals}) reached"
                raise RuntimeError(msg)
            process = await anyio.open_process(
                [command, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=resolved_cwd,
                env=proc_env,
            )
            entry = _TerminalProcess(process=process, output_byte_limit=effective_limit)
            entry.drain_task = asyncio.get_running_loop().create_task(self._drain_output(entry))
            terminal_id = uuid.uuid4().hex
            self._terminals[terminal_id] = entry
            return terminal_id

    async def output(self, terminal_id: str) -> TerminalOutputResult:
        """Return the current captured output snapshot and exit status for `terminal_id`.

        Args:
            terminal_id: Identifier returned by `create`.

        Returns:
            Current output text, truncation flag, and optional exit status.
        """
        entry = self._get_terminal(terminal_id)
        if entry.process.returncode is not None and entry.drain_task is not None and not entry.drain_task.done():
            await self._await_drain_task(entry.drain_task)
        else:
            await anyio.lowlevel.checkpoint()
        exit_code, sig_name = self._decode_exit_status(entry.process.returncode)
        return TerminalOutputResult(
            output=bytes(entry.buffer).decode("utf-8", errors="replace"),
            truncated=entry.truncated,
            exit_code=exit_code,
            signal=sig_name,
        )

    async def wait_for_exit(self, terminal_id: str) -> TerminalExitResult:
        """Wait for the terminal process to terminate and drain remaining output.

        Args:
            terminal_id: Identifier returned by `create`.

        Returns:
            Final exit code or terminating signal name.
        """
        entry = self._get_terminal(terminal_id)
        returncode = await entry.process.wait()
        if entry.drain_task is not None:
            await self._await_drain_task(entry.drain_task)
        exit_code, sig_name = self._decode_exit_status(returncode)
        return TerminalExitResult(exit_code=exit_code, signal=sig_name)

    async def kill(self, terminal_id: str) -> None:
        """Forcibly kill a running terminal process without releasing its handle.

        Args:
            terminal_id: Identifier returned by `create`.
        """
        entry = self._get_terminal(terminal_id)
        if entry.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                entry.process.kill()
            await entry.process.wait()
        if entry.drain_task is not None:
            await self._await_drain_task(entry.drain_task)

    async def release(self, terminal_id: str) -> None:
        """Terminate if running and release all resources for `terminal_id`.

        Args:
            terminal_id: Identifier returned by `create`.
        """
        async with self._lock:
            entry = self._terminals.pop(terminal_id, None)
        if entry is None:
            msg = f"Unknown terminal_id: {terminal_id!r}"
            raise KeyError(msg)
        await self._terminate_entry(entry)

    async def aclose(self) -> None:
        """Idempotently terminate and release all active terminals."""
        async with self._lock:
            entries = list(self._terminals.values())
            self._terminals.clear()
        for entry in entries:
            await self._terminate_entry(entry)

    def _resolve_cwd(self, cwd: str | None) -> Path:
        if cwd is None:
            return self._cwd
        if not cwd or "\x00" in cwd:
            msg = "Working directory must be a non-empty string without NUL bytes"
            raise ValueError(msg)
        candidate = Path(cwd)
        if not candidate.is_absolute():
            candidate = self._cwd / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._cwd):
            msg = f"Working directory {cwd!r} escapes terminal root"
            raise PermissionError(msg)
        if not resolved.is_dir():
            msg = f"Working directory {cwd!r} does not exist or is not a directory"
            raise ValueError(msg)
        return resolved

    def _build_env(self, env: "Mapping[str, str] | None") -> dict[str, str]:
        if self._env_allowlist is None:
            proc_env = dict(os.environ)
            if env is not None:
                proc_env.update(env)
            return proc_env
        proc_env = {key: value for key, value in os.environ.items() if key in self._env_allowlist}
        if env is not None:
            for key, value in env.items():
                if key in self._env_allowlist:
                    proc_env[key] = value
        return proc_env

    @staticmethod
    def _decode_exit_status(returncode: int | None) -> tuple[int | None, str | None]:
        if returncode is None:
            return None, None
        if returncode >= 0:
            return returncode, None
        sig_num = -returncode
        try:
            sig_name = signal_module.Signals(sig_num).name
        except ValueError:
            sig_name = str(sig_num)
        return None, sig_name

    @staticmethod
    async def _await_drain_task(drain_task: "asyncio.Task[None]") -> None:
        """Wait up to `_RELEASE_GRACE_SECONDS` for `drain_task` after process exit."""
        with anyio.move_on_after(_RELEASE_GRACE_SECONDS) as scope:
            try:
                await asyncio.shield(drain_task)
            except asyncio.CancelledError:
                if not drain_task.cancelled():
                    raise
        if scope.cancelled_caught and not drain_task.done():
            drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain_task

    @staticmethod
    async def _drain_output(entry: _TerminalProcess) -> None:
        stream = entry.process.stdout
        if stream is None:
            return
        limit = entry.output_byte_limit
        try:
            async for chunk in stream:
                if not chunk:
                    continue
                if limit == 0:
                    entry.truncated = True
                    continue
                entry.buffer.extend(chunk)
                if len(entry.buffer) > limit:
                    entry.truncated = True
                    excess = len(entry.buffer) - limit
                    del entry.buffer[:excess]
                    while entry.buffer and (entry.buffer[0] & _UTF8_CONT_MASK) == _UTF8_CONT_VALUE:
                        del entry.buffer[0]
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
            return

    def _get_terminal(self, terminal_id: str) -> _TerminalProcess:
        entry = self._terminals.get(terminal_id)
        if entry is None:
            msg = f"Unknown terminal_id: {terminal_id!r}"
            raise KeyError(msg)
        return entry

    async def _terminate_entry(self, entry: _TerminalProcess) -> None:
        if entry.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                entry.process.terminate()
            with anyio.move_on_after(_RELEASE_GRACE_SECONDS):
                await entry.process.wait()
            if entry.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    entry.process.kill()
                await entry.process.wait()
        if entry.drain_task is not None:
            if not entry.drain_task.done():
                entry.drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await entry.drain_task
        await entry.process.aclose()

"""Scoped local filesystem environments for agent tool execution."""

import errno
import os
import shutil
import stat
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

import anyio

from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.core.exceptions import LitestarMCPError

if TYPE_CHECKING:
    from typing_extensions import Self

    from litestar_mcp.core.context import ToolContext

__all__ = (
    "AgentEnvironment",
    "EnvironmentAccessError",
    "EnvironmentScope",
    "LocalEnvironment",
)

EnvironmentScope = Literal["shared", "user", "session"]

_VALID_SCOPES: frozenset[str] = frozenset({"shared", "user", "session"})
_DEFAULT_MAX_FILE_BYTES = 16_777_216


class EnvironmentAccessError(LitestarMCPError, ValueError):
    """Raised when an AgentEnvironment operation escapes its scoped root, follows a symlink, or exceeds size limits."""


@runtime_checkable
class AgentEnvironment(Protocol):
    """Protocol for scoped agent filesystem workspaces."""

    scope: EnvironmentScope
    """Isolation scope (``shared``, ``user``, or ``session``) governing workspace root derivation."""

    async def initialize(self, *, ctx: "ToolContext | None" = None) -> "Path":
        """Initialize and return the scoped workspace root directory."""
        ...

    def resolve_path(self, relative_path: "str | Path") -> "Path":
        """Resolve a workspace-relative path while enforcing containment."""
        ...

    async def read_text(self, relative_path: "str | Path", *, encoding: "str" = "utf-8") -> "str":
        """Read a UTF-8 or custom-encoded text file inside the workspace."""
        ...

    async def read_bytes(self, relative_path: "str | Path") -> "bytes":
        """Read raw bytes from a regular file inside the workspace."""
        ...

    async def write_text(self, relative_path: "str | Path", content: "str", *, encoding: "str" = "utf-8") -> "Path":
        """Write text to a workspace-relative path and return the resolved path."""
        ...

    async def write_bytes(self, relative_path: "str | Path", content: "bytes") -> "Path":
        """Write raw bytes to a workspace-relative path and return the resolved path."""
        ...

    async def list_files(self, relative_path: "str | Path" = ".") -> "list[str]":
        """List sorted POSIX relative paths of regular files beneath ``relative_path``."""
        ...

    async def release(self) -> "None":
        """Release workspace resources and clean up ephemeral state if configured."""
        ...


def _encode_scope_segment(raw: "str") -> "str":
    """Percent-encode an untrusted scope segment and neutralize dot-only segments."""
    if not raw:
        msg = "Scope segment cannot be empty."
        raise EnvironmentAccessError(msg)
    encoded = urllib.parse.quote(raw, safe="")
    if encoded in {".", ".."}:
        encoded = encoded.replace(".", "%2E")
    return encoded


def _assert_not_symlink_dir(path: "Path", label: "str") -> "None":
    """Reject symlinked scope directories and existing non-directory paths."""
    if path.is_symlink():
        msg = f"Symlinks are not permitted for {label}: {path}"
        raise EnvironmentAccessError(msg)
    if path.exists() and not path.is_dir():
        msg = f"Environment {label} is not a directory: {path}"
        raise EnvironmentAccessError(msg)


def _ensure_workspace_directory(
    scoped_root: "Path",
    parent_bound: "Path",
    *,
    create: "bool",
) -> "Path":
    """Create or verify the scoped workspace directory and confirm containment."""
    _assert_not_symlink_dir(scoped_root, "workspace root")
    if create:
        scoped_root.mkdir(parents=True, exist_ok=True)
    elif not scoped_root.exists() or not scoped_root.is_dir():
        msg = f"Workspace root does not exist: {scoped_root}"
        raise EnvironmentAccessError(msg)

    _assert_not_symlink_dir(scoped_root, "workspace root")
    resolved = scoped_root.resolve()
    parent_resolved = parent_bound.resolve()
    if not resolved.is_relative_to(parent_resolved) or resolved == parent_resolved:
        msg = f"Scoped workspace root escapes parent scope boundary: {resolved}"
        raise EnvironmentAccessError(msg)
    return resolved


def _read_bounded_file(path: "Path", max_bytes: "int") -> "bytes":
    """Open ``path`` without following symlinks and read at most ``max_bytes`` bytes."""
    if path.is_symlink():
        msg = f"Symlinks are not permitted inside environment workspace: {path}"
        raise EnvironmentAccessError(msg)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            msg = f"Symlinks are not permitted inside environment workspace: {path}"
            raise EnvironmentAccessError(msg) from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        file_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            msg = f"Environment path is not a regular file: {path}"
            raise EnvironmentAccessError(msg)
        if file_stat.st_size > max_bytes:
            msg = f"File exceeds max_file_bytes ({max_bytes}): {path}"
            raise EnvironmentAccessError(msg)
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        msg = f"File exceeds max_file_bytes ({max_bytes}): {path}"
        raise EnvironmentAccessError(msg)
    return data


def _write_bounded_file(path: "Path", workspace_root: "Path", content: "bytes") -> "None":
    """Create parent directories under containment and write ``content`` without following symlinks."""
    rel_parts = path.relative_to(workspace_root).parts
    current = workspace_root
    for part in rel_parts[:-1]:
        current = current / part
        if current.is_symlink():
            msg = f"Symlinks are not permitted inside environment workspace: {current}"
            raise EnvironmentAccessError(msg)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or not path.parent.resolve().is_relative_to(workspace_root):
        msg = f"Parent directory escapes environment workspace: {path.parent}"
        raise EnvironmentAccessError(msg)
    if path.is_symlink():
        msg = f"Symlinks are not permitted inside environment workspace: {path}"
        raise EnvironmentAccessError(msg)
    if path.exists() and path.is_dir():
        msg = f"Environment path is a directory: {path}"
        raise EnvironmentAccessError(msg)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o666)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            msg = f"Symlinks are not permitted inside environment workspace: {path}"
            raise EnvironmentAccessError(msg) from exc
        raise
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)


def _walk_workspace_files(target: "Path", workspace_root: "Path") -> "list[str]":
    """Collect sorted POSIX relative paths under ``target`` without following symlinks."""
    if not target.exists() or target.is_symlink() or not target.is_dir():
        return []
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(dirname for dirname in dirnames if not (current_dir / dirname).is_symlink())
        for filename in sorted(filenames):
            candidate = current_dir / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if not resolved.is_relative_to(workspace_root):
                continue
            files.append(candidate.relative_to(workspace_root).as_posix())
    files.sort()
    return files


class LocalEnvironment:
    """Local filesystem AgentEnvironment enforcing scope isolation and symlink-safe path containment."""

    __slots__ = (
        "_base_root",
        "_cleanup_on_release",
        "_create",
        "_max_file_bytes",
        "_root_input",
        "_workspace_root",
        "scope",
    )

    def __init__(
        self,
        root: "str | Path",
        *,
        scope: "EnvironmentScope" = "session",
        create: "bool" = True,
        cleanup_on_release: "bool" = False,
        max_file_bytes: "int" = _DEFAULT_MAX_FILE_BYTES,
    ) -> "None":
        """Configure a local scoped workspace environment.

        Args:
            root: Base directory beneath which scoped workspaces are derived.
            scope: Isolation boundary (``shared``, ``user``, or ``session``).
            create: Whether ``initialize`` creates missing workspace directories.
            cleanup_on_release: Whether ``release`` deletes the scoped workspace directory.
            max_file_bytes: Maximum byte count permitted per read or write operation.

        Raises:
            ValueError: If ``scope`` is unknown or ``max_file_bytes`` is not a positive integer.
            EnvironmentAccessError: If ``root`` is an empty string.
        """
        if scope not in _VALID_SCOPES:
            msg = f"Unsupported environment scope: {scope!r}"
            raise ValueError(msg)
        if isinstance(max_file_bytes, bool) or max_file_bytes <= 0:
            msg = "max_file_bytes must be a positive integer"
            raise ValueError(msg)
        if isinstance(root, str) and not root:
            msg = "Environment root cannot be empty."
            raise EnvironmentAccessError(msg)

        self.scope: EnvironmentScope = scope
        self._root_input: Path = Path(root)
        self._create: bool = create
        self._cleanup_on_release: bool = cleanup_on_release
        self._max_file_bytes: int = max_file_bytes
        self._base_root: Path | None = None
        self._workspace_root: Path | None = None

    @property
    def workspace_root(self) -> "Path | None":
        """Return the resolved scoped workspace root, or ``None`` when uninitialized or released."""
        return self._workspace_root

    async def __aenter__(self) -> "Self":
        """Initialize the workspace with default context when not yet initialized."""
        if self._workspace_root is None:
            await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: "type[BaseException] | None",
        exc_val: "BaseException | None",
        exc_tb: "object",
    ) -> "None":
        """Release workspace resources on exit."""
        await self.release()

    async def initialize(self, *, ctx: "ToolContext | None" = None) -> "Path":
        """Derive, validate, and optionally create the scoped workspace directory.

        Args:
            ctx: Optional tool execution context providing caller owner and session identifiers.

        Returns:
            Resolved path to the scoped workspace directory.

        Raises:
            EnvironmentAccessError: If root or scope paths are symlinks, escape boundaries,
                contain empty encoded segments, or do not exist when ``create=False``.
        """
        raw_owner = (ctx.owner_key() if ctx is not None else None) or ANONYMOUS_OWNER
        raw_session = ctx.session_id if ctx is not None and ctx.session_id else "default"

        def _init_sync() -> "tuple[Path, Path]":
            _assert_not_symlink_dir(self._root_input, "root")
            base_root = self._root_input.resolve()
            _assert_not_symlink_dir(base_root, "base root")

            if self.scope == "shared":
                parent_bound = base_root
                scoped_root = base_root / "shared"
            elif self.scope == "user":
                safe_owner = _encode_scope_segment(raw_owner)
                users_dir = base_root / "users"
                _assert_not_symlink_dir(users_dir, "users directory")
                parent_bound = users_dir
                scoped_root = users_dir / safe_owner
            else:
                safe_owner = _encode_scope_segment(raw_owner)
                safe_session = _encode_scope_segment(raw_session)
                sessions_dir = base_root / "sessions"
                _assert_not_symlink_dir(sessions_dir, "sessions directory")
                owner_dir = sessions_dir / safe_owner
                _assert_not_symlink_dir(owner_dir, "session owner directory")
                parent_bound = owner_dir
                scoped_root = owner_dir / safe_session

            _assert_not_symlink_dir(scoped_root, "workspace root")
            pre_resolved = scoped_root.resolve()
            parent_resolved = parent_bound.resolve()
            if not pre_resolved.is_relative_to(parent_resolved) or pre_resolved == parent_resolved:
                msg = f"Scoped workspace root escapes parent scope boundary: {pre_resolved}"
                raise EnvironmentAccessError(msg)

            resolved = _ensure_workspace_directory(scoped_root, parent_bound, create=self._create)
            return base_root, resolved

        base_root, resolved = await anyio.to_thread.run_sync(_init_sync)
        self._base_root = base_root
        self._workspace_root = resolved
        return resolved

    def resolve_path(self, relative_path: "str | Path") -> "Path":
        """Resolve ``relative_path`` beneath the active workspace root.

        Args:
            relative_path: Workspace-relative path string or ``Path``.

        Returns:
            Resolved path strictly contained within ``workspace_root``.

        Raises:
            EnvironmentAccessError: If the environment is uninitialized/released, the path
                uses absolute/traversal/backslash/NUL syntax, or any segment is a symlink.
        """
        workspace_root = self._workspace_root
        if workspace_root is None:
            msg = "Environment is not initialized or has already been released."
            raise EnvironmentAccessError(msg)
        if workspace_root.is_symlink():
            msg = f"Symlinks are not permitted for workspace root: {workspace_root}"
            raise EnvironmentAccessError(msg)

        raw = str(relative_path)
        if raw == "":
            msg = "Relative path cannot be empty."
            raise EnvironmentAccessError(msg)
        if "\x00" in raw or "\\" in raw:
            msg = f"Invalid characters in environment path: {relative_path!r}"
            raise EnvironmentAccessError(msg)

        candidate = Path(raw)
        if candidate.is_absolute() or raw.startswith("/"):
            msg = f"Absolute paths are not permitted in environment workspace: {relative_path!r}"
            raise EnvironmentAccessError(msg)
        if ".." in candidate.parts:
            msg = f"Parent traversal is not permitted in environment workspace: {relative_path!r}"
            raise EnvironmentAccessError(msg)

        current = workspace_root
        for part in candidate.parts:
            if part in {"", "."}:
                continue
            current = current / part
            if current.is_symlink():
                msg = f"Symlinks are not permitted inside environment workspace: {relative_path!r}"
                raise EnvironmentAccessError(msg)

        resolved = current.resolve()
        if not resolved.is_relative_to(workspace_root):
            msg = f"Path escapes environment workspace: {relative_path!r}"
            raise EnvironmentAccessError(msg)
        return resolved

    async def read_bytes(self, relative_path: "str | Path") -> "bytes":
        """Read bytes from a regular file inside the workspace within ``max_file_bytes``."""
        target = self.resolve_path(relative_path)
        return await anyio.to_thread.run_sync(_read_bounded_file, target, self._max_file_bytes)

    async def read_text(self, relative_path: "str | Path", *, encoding: "str" = "utf-8") -> "str":
        """Read and decode text from a regular file inside the workspace."""
        data = await self.read_bytes(relative_path)
        return data.decode(encoding)

    async def write_bytes(self, relative_path: "str | Path", content: "bytes") -> "Path":
        """Write raw bytes to ``relative_path`` within ``max_file_bytes``."""
        target = self.resolve_path(relative_path)
        workspace_root = self._workspace_root
        if workspace_root is None:
            msg = "Environment is not initialized or has already been released."
            raise EnvironmentAccessError(msg)
        if target == workspace_root:
            msg = "Cannot write directly to the workspace root directory."
            raise EnvironmentAccessError(msg)
        if len(content) > self._max_file_bytes:
            msg = f"Payload exceeds max_file_bytes ({self._max_file_bytes}): {relative_path!r}"
            raise EnvironmentAccessError(msg)
        await anyio.to_thread.run_sync(_write_bounded_file, target, workspace_root, content)
        return target

    async def write_text(self, relative_path: "str | Path", content: "str", *, encoding: "str" = "utf-8") -> "Path":
        """Encode ``content`` and write it to ``relative_path`` inside the workspace."""
        raw = content.encode(encoding)
        return await self.write_bytes(relative_path, raw)

    async def list_files(self, relative_path: "str | Path" = ".") -> "list[str]":
        """Walk ``relative_path`` without following symlinks and return sorted POSIX relative paths."""
        target = self.resolve_path(relative_path)
        workspace_root = self._workspace_root
        if workspace_root is None:
            msg = "Environment is not initialized or has already been released."
            raise EnvironmentAccessError(msg)
        return await anyio.to_thread.run_sync(_walk_workspace_files, target, workspace_root)

    async def release(self) -> "None":
        """Clear the active workspace root and delete the scoped directory when ``cleanup_on_release=True``."""
        workspace_root = self._workspace_root
        base_root = self._base_root
        self._workspace_root = None
        if workspace_root is None or not self._cleanup_on_release:
            return
        if (
            base_root is None
            or workspace_root == base_root
            or not workspace_root.is_relative_to(base_root)
            or workspace_root.is_symlink()
        ):
            msg = f"Refusing to remove unsafe workspace root: {workspace_root}"
            raise EnvironmentAccessError(msg)
        if workspace_root.exists():
            await anyio.to_thread.run_sync(shutil.rmtree, workspace_root)

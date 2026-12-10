"""Session store implementations for agent conversation history persistence."""

import time
from collections import OrderedDict
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

import anyio

from litestar_mcp.agent.spec import AgentMessage
from litestar_mcp.core.serialization import decode_json, encode_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from litestar.stores.base import Store

__all__ = (
    "ANONYMOUS_OWNER",
    "LitestarStoreSessionStore",
    "MemorySessionStore",
    "SessionStore",
)

ANONYMOUS_OWNER = "anonymous"
"""Sentinel owner identifier assigned to unauthenticated agent sessions."""


class SessionStore(Protocol):
    """Persist conversation history keyed by owner and session id."""

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load messages for an owner and session id, returning None if nonexistent."""
        ...

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Persist messages for an owner and session id."""
        ...

    def lock(self, owner: "str", session_id: "str") -> "AbstractAsyncContextManager[None]":
        """Acquire a per-session lock context manager."""
        ...


@dataclass(slots=True)
class _LockEntry:
    """Reference-counted per-session lock preventing premature eviction while held or awaited."""

    lock: "anyio.Lock"
    waiters: "int" = 0


class MemorySessionStore:
    """Process-local LRU session store with TTL expiry and reference-counted per-session locks."""

    def __init__(self, *, max_sessions: "int" = 1024, ttl_seconds: "float" = 3600.0) -> "None":
        """Initialize in-memory session store."""
        self._max_sessions = max_sessions
        self._ttl_seconds = ttl_seconds
        self._sessions: OrderedDict[tuple[str, str], tuple[float, list[AgentMessage]]] = OrderedDict()
        self._locks: dict[tuple[str, str], _LockEntry] = {}

    @asynccontextmanager
    async def lock(self, owner: "str", session_id: "str") -> "AsyncIterator[None]":
        """Acquire a reference-counted per-session lock removed when the last waiter exits."""
        key = (owner, session_id)
        entry = self._locks.get(key)
        if entry is None:
            entry = _LockEntry(lock=anyio.Lock())
            self._locks[key] = entry
        entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and self._locks.get(key) is entry:
                self._locks.pop(key, None)

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load messages if entry exists and has not expired."""
        key = (owner, session_id)
        entry = self._sessions.get(key)
        if entry is None:
            return None
        saved_at, messages = entry
        if time.monotonic() - saved_at > self._ttl_seconds:
            self._sessions.pop(key, None)
            return None
        self._sessions.move_to_end(key)
        return list(messages)

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Store messages and evict oldest when capacity exceeded."""
        key = (owner, session_id)
        self._sessions[key] = (time.monotonic(), list(messages))
        self._sessions.move_to_end(key)
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)

    async def delete(self, owner: "str", session_id: "str") -> "None":
        """Remove stored messages for `(owner, session_id)` if present."""
        self._sessions.pop((owner, session_id), None)


class LitestarStoreSessionStore:
    """Session store over a Litestar Store backend with single-replica process-local locks.

    Per-session locks serialize concurrent turns inside a single worker process.
    Because Litestar ``Store`` backends do not expose distributed locks or
    compare-and-set primitives, multi-replica deployments should coordinate
    concurrent writes externally when needed.
    """

    def __init__(
        self,
        store: "Store",
        *,
        ttl_seconds: "int" = 3600,
        key_prefix: "str" = "litestar_mcp:session",
    ) -> "None":
        """Initialize store backed by Litestar Store."""
        self._store = store
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix
        self._locks: dict[str, _LockEntry] = {}

    def _format_key(self, owner: "str", session_id: "str") -> "str":
        """Format full storage key with percent-encoded owner and session id."""
        return f"{self._key_prefix}:{quote(owner, safe='')}:{quote(session_id, safe='')}"

    @asynccontextmanager
    async def lock(self, owner: "str", session_id: "str") -> "AsyncIterator[None]":
        """Acquire a reference-counted single-replica per-session lock."""
        key = self._format_key(owner, session_id)
        entry = self._locks.get(key)
        if entry is None:
            entry = _LockEntry(lock=anyio.Lock())
            self._locks[key] = entry
        entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and self._locks.get(key) is entry:
                self._locks.pop(key, None)

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load and decode conversation messages from storage backend."""
        key = self._format_key(owner, session_id)
        raw = await self._store.get(key)
        if raw is None:
            return None
        return decode_json(raw, target_type=list[AgentMessage])

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Encode and persist conversation messages to storage backend."""
        key = self._format_key(owner, session_id)
        data = encode_json(list(messages))
        await self._store.set(key, data, expires_in=self._ttl_seconds)

    async def delete(self, owner: "str", session_id: "str") -> "None":
        """Remove persisted conversation messages for `(owner, session_id)` if present."""
        key = self._format_key(owner, session_id)
        await self._store.delete(key)

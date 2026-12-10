"""Owner-isolated ACP session metadata and index persistence."""

import base64
import copy
import inspect
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from urllib.parse import quote

import anyio
import msgspec

from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError, SessionInfo
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.core.serialization import decode_json, encode_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from litestar.stores.base import Store

    from litestar_mcp.agent.sessions import SessionStore

__all__ = (
    "ACPSessionIndex",
    "ACPSessionMetadata",
)


async def _delete_session_history(sessions: "SessionStore", owner: "str", session_id: "str") -> "None":
    """Remove conversation history for `(owner, session_id)` when `sessions` supports `delete`."""
    delete_fn = getattr(sessions, "delete", None)
    if not callable(delete_fn):
        return
    async with sessions.lock(owner, session_id):
        result = delete_fn(owner, session_id)
        if inspect.isawaitable(result):
            await result


@dataclass(slots=True)
class _OwnerLockEntry:
    """Reference-counted per-owner lock preventing premature cleanup while awaited."""

    lock: anyio.Lock
    waiters: int = 0


class ACPSessionMetadata(msgspec.Struct, kw_only=True):
    """Persisted metadata describing an ACP session."""

    session_id: str
    """Unique ACP session identifier."""
    owner: str
    """Owner identifier scoping session visibility and isolation."""
    created_at: str
    """ISO-8601 UTC timestamp when the session was created."""
    updated_at: str
    """ISO-8601 UTC timestamp when the session was last updated."""
    cwd: str = ""
    """Workspace working directory associated with the session."""
    mode_id: str | None = None
    """Optional active mode or specialist identifier."""
    config_values: dict[str, str] = msgspec.field(default_factory=dict)
    """Active session configuration option values keyed by option id."""
    title: str | None = None
    """Optional human-readable session title."""

    def to_session_info(self) -> SessionInfo:
        """Convert this metadata record into an ACP `SessionInfo` wire struct.

        Returns:
            ACP `SessionInfo` summary populated from this metadata record.
        """
        return SessionInfo(
            session_id=self.session_id,
            cwd=self.cwd,
            title=self.title,
            updated_at=self.updated_at,
        )


class ACPSessionIndex:
    """Owner-isolated index for ACP session metadata over memory or a Litestar `Store`.

    When backed by a Litestar `Store`, each session's metadata lives under its
    own percent-encoded key with an explicit `expires_in` TTL, so lookups,
    updates, and deletes by session ID are safe across workers. The per-owner
    list of session IDs is one key that is read, changed, and written back
    under a process-local `anyio.Lock`. Litestar `Store` has no
    compare-and-set, so two workers that change the same owner's list at once
    can drop an entry from `list_sessions` and from `max_sessions_per_owner`
    eviction until that session is next updated. Run a single worker, or route
    each owner to one worker, when the listing must be exact.
    """

    __slots__ = (
        "_key_prefix",
        "_locks",
        "_max_sessions_per_owner",
        "_memory_index",
        "_memory_meta",
        "_on_evict",
        "_store",
        "_ttl_seconds",
    )

    def __init__(
        self,
        *,
        store: "Store | None" = None,
        ttl_seconds: int = 3600,
        key_prefix: str = "litestar_mcp:acp",
        max_sessions_per_owner: int = 256,
        on_evict: "Callable[[str, str], Awaitable[None]] | None" = None,
    ) -> None:
        """Initialize the ACP session metadata index.

        Args:
            store: Optional Litestar `Store` backend. Uses process-local memory
                when `None`.
            ttl_seconds: Expiration TTL in seconds for keys written to `store`.
            key_prefix: Prefix applied to metadata and owner-index store keys.
            max_sessions_per_owner: Maximum sessions retained per owner before
                evicting the oldest session.
            on_evict: Optional async callback `(owner, session_id)` invoked after
                an oldest session is evicted due to `max_sessions_per_owner`.

        Raises:
            ValueError: If `ttl_seconds` or `max_sessions_per_owner` is not a
                positive integer.
        """
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            msg = f"ttl_seconds must be a positive integer, got {ttl_seconds!r}"
            raise ValueError(msg)
        if isinstance(max_sessions_per_owner, bool) or max_sessions_per_owner <= 0:
            msg = f"max_sessions_per_owner must be a positive integer, got {max_sessions_per_owner!r}"
            raise ValueError(msg)
        self._store = store
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix
        self._max_sessions_per_owner = max_sessions_per_owner
        self._on_evict = on_evict
        self._memory_meta: dict[str, ACPSessionMetadata] = {}
        self._memory_index: dict[str, list[str]] = {}
        self._locks: dict[str, _OwnerLockEntry] = {}

    async def create(
        self,
        owner: str,
        *,
        cwd: str = "",
        mode_id: str | None = None,
        config_values: dict[str, str] | None = None,
        title: str | None = None,
        session_id: str | None = None,
    ) -> ACPSessionMetadata:
        """Create and persist a new ACP session metadata record for `owner`.

        Args:
            owner: Owner identifier scoping the session.
            cwd: Workspace working directory associated with the session.
            mode_id: Optional initial mode or specialist identifier.
            config_values: Optional initial configuration option values.
            title: Optional human-readable session title.
            session_id: Optional explicit session ID; generates a UUID hex string
                when omitted.

        Returns:
            Newly created `ACPSessionMetadata`.
        """
        resolved_owner = self._normalize_owner(owner)
        resolved_id = session_id if session_id is not None else uuid.uuid4().hex
        now = self._utc_now_iso()
        metadata = ACPSessionMetadata(
            session_id=resolved_id,
            owner=resolved_owner,
            cwd=cwd,
            mode_id=mode_id,
            config_values=dict(config_values) if config_values else {},
            title=title,
            created_at=now,
            updated_at=now,
        )
        async with self._owner_lock(resolved_owner):
            await self._save_meta_unlocked(metadata)
            evicted = await self._upsert_index_unlocked(resolved_owner, resolved_id)
        await self._notify_evicted(resolved_owner, evicted)
        return self._clone_metadata(metadata)

    async def get(self, owner: str, session_id: str) -> ACPSessionMetadata | None:
        """Retrieve session metadata for `owner` and `session_id`.

        Args:
            owner: Owner identifier scoping the lookup.
            session_id: Session identifier to load.

        Returns:
            Matching `ACPSessionMetadata`, or `None` if absent or owned by
            another principal.
        """
        resolved_owner = self._normalize_owner(owner)
        return await self._load_meta_unlocked(resolved_owner, session_id)

    async def update(self, metadata: ACPSessionMetadata) -> ACPSessionMetadata:
        """Advance `updated_at` and persist updated session metadata.

        Args:
            metadata: Metadata record containing updated field values.

        Returns:
            Persisted `ACPSessionMetadata` with a monotonically advanced
            `updated_at` timestamp.
        """
        resolved_owner = self._normalize_owner(metadata.owner)
        updated = msgspec.structs.replace(
            metadata,
            owner=resolved_owner,
            config_values=dict(metadata.config_values),
            updated_at=self._next_updated_at(metadata.updated_at),
        )
        async with self._owner_lock(resolved_owner):
            await self._save_meta_unlocked(updated)
            evicted = await self._upsert_index_unlocked(resolved_owner, updated.session_id)
        await self._notify_evicted(resolved_owner, evicted)
        return self._clone_metadata(updated)

    async def update_if_exists(self, metadata: ACPSessionMetadata) -> ACPSessionMetadata | None:
        """Advance `updated_at` and persist metadata only when the session still exists.

        Prevents in-flight turns from resurrecting sessions concurrently removed
        by `delete`.

        Args:
            metadata: Metadata record containing updated field values.

        Returns:
            Persisted `ACPSessionMetadata` if the session still exists for its
            owner, or `None` if it was already deleted or expired.
        """
        resolved_owner = self._normalize_owner(metadata.owner)
        async with self._owner_lock(resolved_owner):
            existing = await self._load_meta_unlocked(resolved_owner, metadata.session_id)
            if existing is None:
                return None
            updated = msgspec.structs.replace(
                metadata,
                owner=resolved_owner,
                config_values=dict(metadata.config_values),
                updated_at=self._next_updated_at(max(existing.updated_at, metadata.updated_at)),
            )
            await self._save_meta_unlocked(updated)
            evicted = await self._upsert_index_unlocked(resolved_owner, updated.session_id)
        await self._notify_evicted(resolved_owner, evicted)
        return self._clone_metadata(updated)

    async def list_sessions(
        self,
        owner: str,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[ACPSessionMetadata], str | None]:
        """List persisted sessions for `owner` with optional `cwd` filtering and pagination.

        Expired entries whose metadata keys have been evicted from `store` are
        pruned from the owner's index during listing.

        Args:
            owner: Owner identifier scoping the listing.
            cwd: Optional workspace directory filter applied when non-empty.
            cursor: Optional opaque pagination cursor from a previous page.
            limit: Maximum number of sessions returned in this page.

        Returns:
            Tuple of `(sessions, next_cursor)` where `next_cursor` is `None`
            when no additional pages remain.

        Raises:
            ValueError: If `limit` is not positive or `cursor` is malformed.
        """
        if isinstance(limit, bool) or limit <= 0:
            msg = f"limit must be a positive integer, got {limit!r}"
            raise ValueError(msg)
        offset = self._decode_cursor(cursor)
        resolved_owner = self._normalize_owner(owner)

        async with self._owner_lock(resolved_owner):
            session_ids = await self._load_owner_ids(resolved_owner)
            live_ids: list[str] = []
            live_items: list[ACPSessionMetadata] = []
            for sid in session_ids:
                meta = await self._load_meta_unlocked(resolved_owner, sid)
                if meta is not None:
                    live_ids.append(sid)
                    live_items.append(meta)
            if len(live_ids) != len(session_ids):
                await self._save_owner_ids(resolved_owner, live_ids)

        filtered = [item for item in live_items if item.cwd == cwd] if cwd else live_items
        page = filtered[offset : offset + limit]
        next_cursor = self._encode_cursor(offset + limit) if (offset + limit) < len(filtered) else None
        return page, next_cursor

    async def fork(
        self,
        owner: str,
        source_session_id: str,
        sessions: "SessionStore",
        *,
        cwd: str | None = None,
    ) -> ACPSessionMetadata:
        """Fork an existing session and its persisted conversation history for `owner`.

        Args:
            owner: Owner identifier scoping source and forked sessions.
            source_session_id: Identifier of the source session to copy.
            sessions: `SessionStore` holding conversation `AgentMessage` history.
            cwd: Optional workspace directory override for the forked session.

        Returns:
            Newly created `ACPSessionMetadata` for the forked session.

        Raises:
            ACPError: With `ACP_RESOURCE_NOT_FOUND` (`-32002`) if the source
                session metadata does not exist for `owner`.
        """
        resolved_owner = self._normalize_owner(owner)
        source = await self.get(resolved_owner, source_session_id)
        if source is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {source_session_id}")

        async with sessions.lock(resolved_owner, source_session_id):
            history = await sessions.load(resolved_owner, source_session_id)

        forked_cwd = cwd or source.cwd
        forked_meta = await self.create(
            resolved_owner,
            cwd=forked_cwd,
            mode_id=source.mode_id,
            config_values=dict(source.config_values),
            title=source.title,
        )
        copied_history = copy.deepcopy(history) if history is not None else []
        async with sessions.lock(resolved_owner, forked_meta.session_id):
            await sessions.save(resolved_owner, forked_meta.session_id, copied_history)
        return forked_meta

    async def delete(self, owner: str, session_id: str) -> bool:
        """Delete session metadata and remove `session_id` from `owner`'s index.

        Args:
            owner: Owner identifier scoping the deletion.
            session_id: Session identifier to remove.

        Returns:
            `True` if the session existed for `owner`, `False` otherwise.
        """
        resolved_owner = self._normalize_owner(owner)
        async with self._owner_lock(resolved_owner):
            existing = await self._load_meta_unlocked(resolved_owner, session_id)
            existed = existing is not None
            await self._delete_meta_unlocked(resolved_owner, session_id)
            session_ids = await self._load_owner_ids(resolved_owner)
            if session_id in session_ids:
                session_ids.remove(session_id)
                await self._save_owner_ids(resolved_owner, session_ids)
        return existed

    @staticmethod
    def _utc_now_iso() -> str:
        """Return the current UTC timestamp formatted as an ISO-8601 `Z` string."""
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _next_updated_at(previous: str) -> str:
        """Return an ISO-8601 UTC timestamp strictly later than `previous`."""
        now = datetime.now(timezone.utc)
        try:
            prev_dt = datetime.fromisoformat(previous.replace("Z", "+00:00"))
        except ValueError:
            return now.isoformat().replace("+00:00", "Z")
        if prev_dt.tzinfo is None:
            prev_dt = prev_dt.replace(tzinfo=timezone.utc)
        if now <= prev_dt:
            now = prev_dt + timedelta(microseconds=1)
        return now.isoformat().replace("+00:00", "Z")

    @staticmethod
    def _encode_cursor(offset: int) -> str:
        """Encode a non-negative pagination offset into an opaque cursor string."""
        return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii")

    @staticmethod
    def _decode_cursor(cursor: str | None) -> int:
        """Decode an opaque pagination cursor into a non-negative integer offset."""
        if cursor is None:
            return 0
        try:
            decoded = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
            offset = int(decoded)
        except (ValueError, UnicodeDecodeError) as exc:
            msg = f"Invalid pagination cursor: {cursor!r}"
            raise ValueError(msg) from exc
        if offset < 0:
            msg = f"Invalid pagination cursor: {cursor!r}"
            raise ValueError(msg)
        return offset

    @staticmethod
    def _clone_metadata(metadata: ACPSessionMetadata) -> ACPSessionMetadata:
        """Return a copy of `metadata` with an independent `config_values` mapping."""
        return msgspec.structs.replace(metadata, config_values=dict(metadata.config_values))

    @staticmethod
    def _normalize_owner(owner: str) -> str:
        """Resolve an empty owner string to `ANONYMOUS_OWNER`."""
        return owner or ANONYMOUS_OWNER

    def _meta_key(self, owner: str, session_id: str) -> str:
        """Format the percent-encoded metadata key for an owner and session."""
        return f"{self._key_prefix}:meta:{quote(owner, safe='')}:{quote(session_id, safe='')}"

    def _index_key(self, owner: str) -> str:
        """Format the percent-encoded owner session-list key."""
        return f"{self._key_prefix}:index:{quote(owner, safe='')}"

    @asynccontextmanager
    async def _owner_lock(self, owner: str) -> "AsyncIterator[None]":
        """Acquire a reference-counted per-owner lock removed when idle."""
        entry = self._locks.get(owner)
        if entry is None:
            entry = _OwnerLockEntry(lock=anyio.Lock())
            self._locks[owner] = entry
        entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and self._locks.get(owner) is entry:
                self._locks.pop(owner, None)

    async def _load_owner_ids(self, owner: str) -> list[str]:
        """Load the ordered list of session IDs for `owner`."""
        if self._store is None:
            return list(self._memory_index.get(owner, ()))
        raw = await self._store.get(self._index_key(owner))
        if raw is None:
            return []
        return decode_json(raw, target_type=list[str])

    async def _save_owner_ids(self, owner: str, session_ids: list[str]) -> None:
        """Persist or delete the ordered list of session IDs for `owner`."""
        if self._store is None:
            if session_ids:
                self._memory_index[owner] = list(session_ids)
            else:
                self._memory_index.pop(owner, None)
            return
        index_key = self._index_key(owner)
        if not session_ids:
            await self._store.delete(index_key)
            return
        await self._store.set(index_key, encode_json(session_ids), expires_in=self._ttl_seconds)

    async def _load_meta_unlocked(self, owner: str, session_id: str) -> ACPSessionMetadata | None:
        """Load session metadata for `owner` and `session_id` without acquiring locks."""
        meta_key = self._meta_key(owner, session_id)
        if self._store is None:
            meta = self._memory_meta.get(meta_key)
            if meta is None or meta.owner != owner:
                return None
            return self._clone_metadata(meta)
        raw = await self._store.get(meta_key)
        if raw is None:
            return None
        meta = decode_json(raw, target_type=ACPSessionMetadata)
        if meta.owner != owner:
            return None
        return meta

    async def _save_meta_unlocked(self, metadata: ACPSessionMetadata) -> None:
        """Persist session metadata without acquiring locks."""
        meta_key = self._meta_key(metadata.owner, metadata.session_id)
        if self._store is None:
            self._memory_meta[meta_key] = self._clone_metadata(metadata)
            return
        await self._store.set(meta_key, encode_json(metadata), expires_in=self._ttl_seconds)

    async def _delete_meta_unlocked(self, owner: str, session_id: str) -> None:
        """Remove session metadata without acquiring locks."""
        meta_key = self._meta_key(owner, session_id)
        if self._store is None:
            self._memory_meta.pop(meta_key, None)
            return
        await self._store.delete(meta_key)

    async def _upsert_index_unlocked(self, owner: str, session_id: str) -> list[str]:
        """Promote `session_id` to most-recent in `owner`'s index and return evicted IDs."""
        session_ids = await self._load_owner_ids(owner)
        if session_id in session_ids:
            session_ids.remove(session_id)
        session_ids.insert(0, session_id)
        evicted: list[str] = []
        while len(session_ids) > self._max_sessions_per_owner:
            evicted_id = session_ids.pop()
            await self._delete_meta_unlocked(owner, evicted_id)
            evicted.append(evicted_id)
        await self._save_owner_ids(owner, session_ids)
        return evicted

    async def _notify_evicted(self, owner: str, evicted_ids: list[str]) -> None:
        """Invoke `on_evict` for each evicted session ID outside the owner lock."""
        if self._on_evict is None or not evicted_ids:
            return
        for evicted_id in evicted_ids:
            await self._on_evict(owner, evicted_id)

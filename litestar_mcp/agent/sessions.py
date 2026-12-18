"""Session store implementations for agent conversation history and scoped state persistence."""

import time
from collections import OrderedDict
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast, overload
from urllib.parse import quote

import anyio
import msgspec

from litestar_mcp.agent.spec import AgentMessage
from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.serialization import decode_json, encode_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from litestar.stores.base import Store

__all__ = (
    "ANONYMOUS_OWNER",
    "APP_STATE_PREFIX",
    "TEMP_STATE_PREFIX",
    "USER_STATE_PREFIX",
    "BufferedSessionStore",
    "LitestarStoreSessionStore",
    "MemorySessionStore",
    "SessionRevisionConflictError",
    "SessionSnapshot",
    "SessionStateError",
    "SessionStore",
    "partition_scoped_state",
)

ANONYMOUS_OWNER = "anonymous"
"""Sentinel owner identifier assigned to unauthenticated agent sessions."""

APP_STATE_PREFIX = "app:"
"""State key prefix shared across all owners and sessions."""

USER_STATE_PREFIX = "user:"
"""State key prefix scoped to an individual owner across sessions."""

TEMP_STATE_PREFIX = "temp:"
"""State key prefix for ephemeral per-turn state never persisted to backing storage."""

_MISSING = object()
_KeyT = TypeVar("_KeyT")


class SessionStateError(LitestarMCPError):
    """Base error raised for session state and snapshot persistence failures."""


class SessionRevisionConflictError(SessionStateError):
    """Raised when `save_snapshot` observes a mismatched `expected_revision`."""


class SessionSnapshot(msgspec.Struct, kw_only=True):
    """Versioned session snapshot with scoped state and turn checkpoints."""

    messages: "list[AgentMessage]" = msgspec.field(default_factory=list)
    """Ordered conversation messages belonging to this session."""
    state: "dict[str, Any]" = msgspec.field(default_factory=dict)
    """Session-scoped state dictionary persisted only for this owner and session."""
    app_state: "dict[str, Any]" = msgspec.field(default_factory=dict)
    """Application-scoped state dictionary shared across all owners and sessions."""
    user_state: "dict[str, Any]" = msgspec.field(default_factory=dict)
    """Owner-scoped state dictionary shared across all sessions for the same owner."""
    revision: "int" = 1
    """Monotonically increasing optimistic concurrency revision counter."""
    turn_checkpoints: "list[int]" = msgspec.field(default_factory=list)
    """Message indices marking user-turn boundaries for rewind."""


class _StoredSessionRecord(msgspec.Struct, kw_only=True):
    messages: "list[AgentMessage]" = msgspec.field(default_factory=list)
    state: "dict[str, Any]" = msgspec.field(default_factory=dict)
    revision: "int" = 1
    turn_checkpoints: "list[int]" = msgspec.field(default_factory=list)


@dataclass(slots=True)
class _SessionRecord:
    messages: "list[AgentMessage]"
    state: "dict[str, Any]" = field(default_factory=dict)
    revision: "int" = 1
    turn_checkpoints: "list[int]" = field(default_factory=list)


def partition_scoped_state(
    state: "Mapping[str, Any]",
) -> "tuple[dict[str, Any], dict[str, Any], dict[str, Any]]":
    """Partition state keys into `(session_state, app_state, user_state)`, dropping `temp:*` keys.

    Args:
        state: Source state mapping potentially containing `app:`, `user:`, and `temp:` prefixes.

    Returns:
        Tuple of `(session_state, app_state, user_state)` dictionaries with prefixes stripped
        from `app_state` and `user_state`, and all `temp:` entries omitted.
    """
    session_state: dict[str, Any] = {}
    app_state: dict[str, Any] = {}
    user_state: dict[str, Any] = {}
    for key, value in state.items():
        if key.startswith(TEMP_STATE_PREFIX):
            continue
        if key.startswith(APP_STATE_PREFIX):
            app_state[key[len(APP_STATE_PREFIX) :]] = value
        elif key.startswith(USER_STATE_PREFIX):
            user_state[key[len(USER_STATE_PREFIX) :]] = value
        else:
            session_state[key] = value
    return session_state, app_state, user_state


def _extract_scoped_updates(
    snapshot: "SessionSnapshot",
) -> "tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]":
    """Split a snapshot's state fields into session, app, user, and ephemeral temp updates."""
    session_state, app_updates, user_updates = partition_scoped_state(snapshot.state)
    temp_updates = {key: value for key, value in snapshot.state.items() if key.startswith(TEMP_STATE_PREFIX)}
    explicit_app = {
        key.removeprefix(APP_STATE_PREFIX): value
        for key, value in snapshot.app_state.items()
        if not key.startswith(TEMP_STATE_PREFIX)
    }
    explicit_user = {
        key.removeprefix(USER_STATE_PREFIX): value
        for key, value in snapshot.user_state.items()
        if not key.startswith(TEMP_STATE_PREFIX)
    }
    merged_app_updates = {**explicit_app, **app_updates}
    merged_user_updates = {**explicit_user, **user_updates}
    return session_state, merged_app_updates, merged_user_updates, temp_updates


def _compute_rewound_snapshot(
    snapshot: "SessionSnapshot",
    *,
    to_index: "int | None" = None,
    turns: "int" = 1,
) -> "SessionSnapshot":
    """Compute a rewound snapshot targeting `to_index` or `turns` user-turn boundaries."""
    messages = list(snapshot.messages)
    if to_index is not None:
        if to_index < 0 or to_index > len(messages):
            msg = f"to_index {to_index} out of range for session with {len(messages)} messages"
            raise ValueError(msg)
        cutoff = to_index
        source_checkpoints = list(snapshot.turn_checkpoints)
    else:
        boundaries = (
            list(snapshot.turn_checkpoints)
            if snapshot.turn_checkpoints
            else [idx for idx, message in enumerate(messages) if message.role == "user"]
        )
        if turns == 0:
            cutoff = len(messages)
        elif turns >= len(boundaries):
            cutoff = 0
        else:
            cutoff = boundaries[-turns]
        source_checkpoints = boundaries

    return SessionSnapshot(
        messages=messages[:cutoff],
        state=dict(snapshot.state),
        app_state=dict(snapshot.app_state),
        user_state=dict(snapshot.user_state),
        revision=snapshot.revision,
        turn_checkpoints=[checkpoint for checkpoint in source_checkpoints if checkpoint < cutoff],
    )


def _merge_checkpoints_on_save(
    existing_checkpoints: "Sequence[int]",
    existing_message_count: "int",
    messages: "Sequence[AgentMessage]",
) -> "list[int]":
    """Keep valid existing checkpoints and append newly added user message indices."""
    if not existing_checkpoints:
        return []
    kept = [checkpoint for checkpoint in existing_checkpoints if checkpoint < len(messages)]
    for idx in range(existing_message_count, len(messages)):
        if messages[idx].role == "user" and idx not in kept:
            kept.append(idx)
    return kept


async def _rewind_session_store(
    store: "MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore",
    owner: "str",
    session_id: "str",
    *,
    to_index: "int | None" = None,
    turns: "int" = 1,
) -> "list[AgentMessage] | None":
    """Validate bounds and rewind a snapshot-capable session store under its per-session lock."""
    if turns < 0:
        msg = "turns must be non-negative"
        raise ValueError(msg)
    if to_index is not None and to_index < 0:
        msg = "to_index must be non-negative"
        raise ValueError(msg)
    async with store.lock(owner, session_id):
        snapshot = await store.load_snapshot(owner, session_id)
        if snapshot is None:
            return None
        rewound = _compute_rewound_snapshot(snapshot, to_index=to_index, turns=turns)
        saved = await store.save_snapshot(owner, session_id, rewound, expected_revision=snapshot.revision)
        return list(saved.messages)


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
    owner_task_id: "int | None" = None
    depth: "int" = 0


@asynccontextmanager
async def _acquire_reentrant_lock(locks: "dict[_KeyT, _LockEntry]", key: "_KeyT") -> "AsyncIterator[None]":
    """Acquire a reference-counted per-key lock that is reentrant within the same task."""
    current_task_id = anyio.get_current_task().id
    entry = locks.get(key)
    if entry is None:
        entry = _LockEntry(lock=anyio.Lock())
        locks[key] = entry
    if entry.owner_task_id == current_task_id:
        entry.depth += 1
        try:
            yield
        finally:
            entry.depth -= 1
        return

    entry.waiters += 1
    try:
        async with entry.lock:
            entry.owner_task_id = current_task_id
            entry.depth = 1
            try:
                yield
            finally:
                entry.owner_task_id = None
                entry.depth = 0
    finally:
        entry.waiters -= 1
        if entry.waiters == 0 and locks.get(key) is entry:
            locks.pop(key, None)


class MemorySessionStore:
    """Process-local LRU session store with TTL expiry, scoped state, and per-session locks."""

    def __init__(self, *, max_sessions: "int" = 1024, ttl_seconds: "float" = 3600.0) -> "None":
        """Initialize in-memory session store."""
        self._max_sessions = max_sessions
        self._ttl_seconds = ttl_seconds
        self._sessions: OrderedDict[tuple[str, str], tuple[float, _SessionRecord]] = OrderedDict()
        self._app_state: tuple[float, dict[str, Any]] | None = None
        self._user_states: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[tuple[str, str], _LockEntry] = {}

    def _get_record(self, owner: "str", session_id: "str") -> "_SessionRecord | None":
        """Return unexpired session record and refresh LRU order, or None if missing/expired."""
        key = (owner, session_id)
        entry = self._sessions.get(key)
        if entry is None:
            return None
        saved_at, record = entry
        if time.monotonic() - saved_at > self._ttl_seconds:
            self._sessions.pop(key, None)
            return None
        self._sessions.move_to_end(key)
        return record

    def _get_app_state(self) -> "dict[str, Any]":
        """Return unexpired application-scoped state copy."""
        if self._app_state is None:
            return {}
        saved_at, data = self._app_state
        if time.monotonic() - saved_at > self._ttl_seconds:
            self._app_state = None
            return {}
        return dict(data)

    def _get_user_state(self, owner: "str") -> "dict[str, Any]":
        """Return unexpired owner-scoped state copy."""
        entry = self._user_states.get(owner)
        if entry is None:
            return {}
        saved_at, data = entry
        if time.monotonic() - saved_at > self._ttl_seconds:
            self._user_states.pop(owner, None)
            return {}
        return dict(data)

    async def _load_scoped_states(self, owner: "str") -> "tuple[dict[str, Any], dict[str, Any]]":
        """Return `(app_state, user_state)` for the given owner."""
        return self._get_app_state(), self._get_user_state(owner)

    def lock(self, owner: "str", session_id: "str") -> "AbstractAsyncContextManager[None]":
        """Acquire a reference-counted per-session lock removed when the last waiter exits."""
        return _acquire_reentrant_lock(self._locks, (owner, session_id))

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load messages if entry exists and has not expired."""
        record = self._get_record(owner, session_id)
        if record is None:
            return None
        return list(record.messages)

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Store messages and evict oldest when capacity exceeded."""
        key = (owner, session_id)
        existing = self._get_record(owner, session_id)
        now = time.monotonic()
        if existing is not None:
            record = _SessionRecord(
                messages=list(messages),
                state=dict(existing.state),
                revision=existing.revision + 1,
                turn_checkpoints=_merge_checkpoints_on_save(
                    existing.turn_checkpoints,
                    len(existing.messages),
                    messages,
                ),
            )
        else:
            record = _SessionRecord(messages=list(messages))
        self._sessions[key] = (now, record)
        self._sessions.move_to_end(key)
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)

    async def load_snapshot(self, owner: "str", session_id: "str") -> "SessionSnapshot | None":
        """Load versioned session snapshot merged with `app_state` and `user_state`."""
        record = self._get_record(owner, session_id)
        if record is None:
            return None
        return SessionSnapshot(
            messages=list(record.messages),
            state=dict(record.state),
            app_state=self._get_app_state(),
            user_state=self._get_user_state(owner),
            revision=record.revision,
            turn_checkpoints=list(record.turn_checkpoints),
        )

    async def save_snapshot(
        self,
        owner: "str",
        session_id: "str",
        snapshot: "SessionSnapshot",
        *,
        expected_revision: "int | None" = None,
    ) -> "SessionSnapshot":
        """Persist a snapshot with optimistic revision checking and scoped state partitioning."""
        async with self.lock(owner, session_id):
            existing = self._get_record(owner, session_id)
            current_revision = existing.revision if existing is not None else 0
            if expected_revision is not None and expected_revision != current_revision:
                msg = (
                    f"Session revision conflict for ({owner!r}, {session_id!r}): "
                    f"expected {expected_revision}, actual {current_revision}"
                )
                raise SessionRevisionConflictError(msg)

            session_state, app_updates, user_updates, _ = _extract_scoped_updates(snapshot)
            merged_app = self._get_app_state()
            merged_app.update(app_updates)
            merged_user = self._get_user_state(owner)
            merged_user.update(user_updates)

            now = time.monotonic()
            if app_updates:
                self._app_state = (now, merged_app)
            if user_updates:
                self._user_states[owner] = (now, merged_user)

            next_revision = current_revision + 1
            record = _SessionRecord(
                messages=list(snapshot.messages),
                state=session_state,
                revision=next_revision,
                turn_checkpoints=list(snapshot.turn_checkpoints),
            )
            key = (owner, session_id)
            self._sessions[key] = (now, record)
            self._sessions.move_to_end(key)
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)

            return SessionSnapshot(
                messages=list(record.messages),
                state=dict(record.state),
                app_state=dict(merged_app),
                user_state=dict(merged_user),
                revision=next_revision,
                turn_checkpoints=list(record.turn_checkpoints),
            )

    async def rewind(
        self,
        owner: "str",
        session_id: "str",
        *,
        to_index: "int | None" = None,
        turns: "int" = 1,
    ) -> "list[AgentMessage] | None":
        """Rewind session messages to `to_index` or back `turns` user-turn boundaries."""
        return await _rewind_session_store(self, owner, session_id, to_index=to_index, turns=turns)

    async def delete(self, owner: "str", session_id: "str") -> "None":
        """Remove stored messages for `(owner, session_id)` if present."""
        self._sessions.pop((owner, session_id), None)


class LitestarStoreSessionStore:
    """Session store over a Litestar Store backend with single-replica process-local locks.

    Per-session locks serialize concurrent turns inside a single worker process.
    Because Litestar `Store` backends do not expose distributed locks or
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
        self._state_lock = anyio.Lock()

    def _format_key(self, owner: "str", session_id: "str") -> "str":
        """Format full storage key with percent-encoded owner and session id."""
        return f"{self._key_prefix}:{quote(owner, safe='')}:{quote(session_id, safe='')}"

    def _format_app_state_key(self) -> "str":
        """Format single-writer storage key for application-scoped state."""
        return f"{self._key_prefix}:app_state"

    def _format_user_state_key(self, owner: "str") -> "str":
        """Format single-writer storage key for owner-scoped state."""
        return f"{self._key_prefix}:state:user:{quote(owner, safe='')}"

    def _decode_record(self, raw: "bytes") -> "_StoredSessionRecord":
        """Decode stored session record, preserving legacy `list[AgentMessage]` JSON compatibility."""
        if raw.lstrip().startswith(b"["):
            messages = decode_json(raw, target_type=list[AgentMessage])
            return _StoredSessionRecord(messages=messages, state={}, revision=1, turn_checkpoints=[])
        return decode_json(raw, target_type=_StoredSessionRecord)

    async def _load_app_state(self) -> "dict[str, Any]":
        """Load persisted application-scoped state dictionary."""
        raw = await self._store.get(self._format_app_state_key())
        if raw is None:
            return {}
        return decode_json(raw, target_type=dict[str, Any])

    async def _load_user_state(self, owner: "str") -> "dict[str, Any]":
        """Load persisted owner-scoped state dictionary."""
        raw = await self._store.get(self._format_user_state_key(owner))
        if raw is None:
            return {}
        return decode_json(raw, target_type=dict[str, Any])

    async def _load_scoped_states(self, owner: "str") -> "tuple[dict[str, Any], dict[str, Any]]":
        """Return `(app_state, user_state)` for the given owner."""
        return await self._load_app_state(), await self._load_user_state(owner)

    def lock(self, owner: "str", session_id: "str") -> "AbstractAsyncContextManager[None]":
        """Acquire a reference-counted single-replica per-session lock."""
        return _acquire_reentrant_lock(self._locks, self._format_key(owner, session_id))

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load and decode conversation messages from storage backend."""
        key = self._format_key(owner, session_id)
        raw = await self._store.get(key)
        if raw is None:
            return None
        return list(self._decode_record(raw).messages)

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Encode and persist conversation messages to storage backend."""
        key = self._format_key(owner, session_id)
        raw = await self._store.get(key)
        if raw is not None:
            existing = self._decode_record(raw)
            record = _StoredSessionRecord(
                messages=list(messages),
                state=dict(existing.state),
                revision=existing.revision + 1,
                turn_checkpoints=_merge_checkpoints_on_save(
                    existing.turn_checkpoints,
                    len(existing.messages),
                    messages,
                ),
            )
        else:
            record = _StoredSessionRecord(messages=list(messages))
        data = encode_json(record)
        await self._store.set(key, data, expires_in=self._ttl_seconds)

    async def load_snapshot(self, owner: "str", session_id: "str") -> "SessionSnapshot | None":
        """Load versioned snapshot merged with persisted `app_state` and `user_state`."""
        key = self._format_key(owner, session_id)
        raw = await self._store.get(key)
        if raw is None:
            return None
        record = self._decode_record(raw)
        app_state = await self._load_app_state()
        user_state = await self._load_user_state(owner)
        return SessionSnapshot(
            messages=list(record.messages),
            state=dict(record.state),
            app_state=app_state,
            user_state=user_state,
            revision=record.revision,
            turn_checkpoints=list(record.turn_checkpoints),
        )

    async def save_snapshot(
        self,
        owner: "str",
        session_id: "str",
        snapshot: "SessionSnapshot",
        *,
        expected_revision: "int | None" = None,
    ) -> "SessionSnapshot":
        """Persist a snapshot with optimistic revision checking inside the per-session lock."""
        async with self.lock(owner, session_id):
            key = self._format_key(owner, session_id)
            raw = await self._store.get(key)
            current_revision = self._decode_record(raw).revision if raw is not None else 0
            if expected_revision is not None and expected_revision != current_revision:
                msg = (
                    f"Session revision conflict for ({owner!r}, {session_id!r}): "
                    f"expected {expected_revision}, actual {current_revision}"
                )
                raise SessionRevisionConflictError(msg)

            session_state, app_updates, user_updates, _ = _extract_scoped_updates(snapshot)
            if app_updates or user_updates:
                async with self._state_lock:
                    merged_app = await self._load_app_state()
                    if app_updates:
                        merged_app.update(app_updates)
                        await self._store.set(
                            self._format_app_state_key(),
                            encode_json(merged_app),
                            expires_in=self._ttl_seconds,
                        )
                    merged_user = await self._load_user_state(owner)
                    if user_updates:
                        merged_user.update(user_updates)
                        await self._store.set(
                            self._format_user_state_key(owner),
                            encode_json(merged_user),
                            expires_in=self._ttl_seconds,
                        )
            else:
                merged_app = await self._load_app_state()
                merged_user = await self._load_user_state(owner)

            next_revision = current_revision + 1
            record = _StoredSessionRecord(
                messages=list(snapshot.messages),
                state=session_state,
                revision=next_revision,
                turn_checkpoints=list(snapshot.turn_checkpoints),
            )
            await self._store.set(key, encode_json(record), expires_in=self._ttl_seconds)
            return SessionSnapshot(
                messages=list(record.messages),
                state=dict(record.state),
                app_state=merged_app,
                user_state=merged_user,
                revision=next_revision,
                turn_checkpoints=list(record.turn_checkpoints),
            )

    async def rewind(
        self,
        owner: "str",
        session_id: "str",
        *,
        to_index: "int | None" = None,
        turns: "int" = 1,
    ) -> "list[AgentMessage] | None":
        """Rewind session messages to `to_index` or back `turns` user-turn boundaries."""
        return await _rewind_session_store(self, owner, session_id, to_index=to_index, turns=turns)

    async def delete(self, owner: "str", session_id: "str") -> "None":
        """Remove persisted conversation messages for `(owner, session_id)` if present."""
        key = self._format_key(owner, session_id)
        await self._store.delete(key)


class BufferedSessionStore:
    """Write-buffering `SessionStore` wrapper deferring backing persistence until flush."""

    def __init__(self, backing: "SessionStore | None" = None) -> "None":
        """Initialize buffered store wrapping `backing` or a default `MemorySessionStore`."""
        self._backing: SessionStore = backing if backing is not None else MemorySessionStore()
        self._held_locks: set[tuple[str, str, int]] = set()
        self._buffer: dict[tuple[str, str], _SessionRecord] = {}
        self._dirty: set[tuple[str, str]] = set()
        self._baseline_revisions: dict[tuple[str, str], int] = {}
        self._expected_revisions: dict[tuple[str, str], int | None] = {}
        self._session_app_deltas: dict[tuple[str, str], dict[str, Any]] = {}
        self._session_user_deltas: dict[tuple[str, str], dict[str, Any]] = {}
        self._temp_states: dict[tuple[str, str], dict[str, Any]] = {}
        self._revision_offsets: dict[tuple[str, str], int] = {}

    @property
    def backing(self) -> "SessionStore":
        """Underlying `SessionStore` receiving flushed session writes."""
        return self._backing

    @asynccontextmanager
    async def lock(self, owner: "str", session_id: "str") -> "AsyncIterator[None]":
        """Acquire the backing lock only once per session and task, including nested saves."""
        key = (owner, session_id, anyio.get_current_task().id)
        if key in self._held_locks:
            yield
            return
        async with self._backing.lock(owner, session_id):
            self._held_locks.add(key)
            try:
                yield
            finally:
                self._held_locks.remove(key)

    async def _load_backing_snapshot(self, owner: "str", session_id: "str") -> "SessionSnapshot | None":
        """Load snapshot from backing store, supporting legacy 3-method `SessionStore` backends."""
        loader = getattr(self._backing, "load_snapshot", None)
        if callable(loader):
            return cast("SessionSnapshot | None", await cast("Any", loader)(owner, session_id))
        messages = await self._backing.load(owner, session_id)
        if messages is None:
            return None
        return SessionSnapshot(messages=list(messages), revision=1)

    async def _load_backing_scoped_states(self, owner: "str") -> "tuple[dict[str, Any], dict[str, Any]]":
        """Load persisted `(app_state, user_state)` from backing store if supported."""
        scoped_loader = getattr(self._backing, "_load_scoped_states", None)
        if callable(scoped_loader):
            return cast("tuple[dict[str, Any], dict[str, Any]]", await cast("Any", scoped_loader)(owner))
        return {}, {}

    async def _effective_scoped_states(self, owner: "str") -> "tuple[dict[str, Any], dict[str, Any]]":
        """Merge backing scoped states with buffered per-session app and user deltas."""
        app_state, user_state = await self._load_backing_scoped_states(owner)
        for delta in self._session_app_deltas.values():
            app_state.update(delta)
        for (delta_owner, _), delta in self._session_user_deltas.items():
            if delta_owner == owner:
                user_state.update(delta)
        return app_state, user_state

    def get_temp_state(self, owner: "str", session_id: "str") -> "dict[str, Any]":
        """Return buffered ephemeral `temp:` state for `(owner, session_id)`."""
        return dict(self._temp_states.get((owner, session_id), {}))

    @overload
    def set_temp_state(self, owner: "str", session_id: "str", state: "Mapping[str, Any]") -> "None": ...

    @overload
    def set_temp_state(self, owner: "str", session_id: "str", state: "str", value: "Any") -> "None": ...

    def set_temp_state(
        self,
        owner: "str",
        session_id: "str",
        state: "Mapping[str, Any] | str",
        value: "Any" = _MISSING,
    ) -> "None":
        """Buffer ephemeral per-turn `temp:` state in memory without persisting to backing storage."""
        key = (owner, session_id)
        bucket = self._temp_states.setdefault(key, {})
        if isinstance(state, str):
            if value is _MISSING:
                msg = "value is required when setting a single temp state key"
                raise ValueError(msg)
            bucket[state] = value
            return
        bucket.update(state)

    async def load(self, owner: "str", session_id: "str") -> "list[AgentMessage] | None":
        """Load messages from the local write buffer or fall back to backing storage."""
        key = (owner, session_id)
        buffered = self._buffer.get(key)
        if buffered is not None:
            return list(buffered.messages)
        return await self._backing.load(owner, session_id)

    async def save(self, owner: "str", session_id: "str", messages: "Sequence[AgentMessage]") -> "None":
        """Buffer message updates in memory until `flush` or `flush_all` is called."""
        key = (owner, session_id)
        async with self.lock(owner, session_id):
            existing = self._buffer.get(key)
            if existing is None:
                backing_snap = await self._load_backing_snapshot(owner, session_id)
                if backing_snap is not None:
                    self._baseline_revisions[key] = backing_snap.revision
                    offset = self._revision_offsets.get(key, 0)
                    existing = _SessionRecord(
                        messages=list(backing_snap.messages),
                        state=dict(backing_snap.state),
                        revision=backing_snap.revision + offset,
                        turn_checkpoints=list(backing_snap.turn_checkpoints),
                    )
                else:
                    self._baseline_revisions[key] = 0
                    self._revision_offsets.pop(key, None)
            if existing is not None:
                record = _SessionRecord(
                    messages=list(messages),
                    state=dict(existing.state),
                    revision=existing.revision + 1,
                    turn_checkpoints=_merge_checkpoints_on_save(
                        existing.turn_checkpoints,
                        len(existing.messages),
                        messages,
                    ),
                )
            else:
                record = _SessionRecord(messages=list(messages))
            self._buffer[key] = record
            self._dirty.add(key)

    async def load_snapshot(self, owner: "str", session_id: "str") -> "SessionSnapshot | None":
        """Load versioned snapshot from buffer or backing store, merged with buffered scoped state."""
        key = (owner, session_id)
        buffered = self._buffer.get(key)
        if buffered is not None:
            app_state, user_state = await self._effective_scoped_states(owner)
            return SessionSnapshot(
                messages=list(buffered.messages),
                state=dict(buffered.state),
                app_state=app_state,
                user_state=user_state,
                revision=buffered.revision,
                turn_checkpoints=list(buffered.turn_checkpoints),
            )
        backing_snap = await self._load_backing_snapshot(owner, session_id)
        if backing_snap is None:
            self._revision_offsets.pop(key, None)
            return None
        offset = self._revision_offsets.get(key, 0)
        app_state, user_state = await self._effective_scoped_states(owner)
        return SessionSnapshot(
            messages=list(backing_snap.messages),
            state=dict(backing_snap.state),
            app_state=app_state,
            user_state=user_state,
            revision=backing_snap.revision + offset,
            turn_checkpoints=list(backing_snap.turn_checkpoints),
        )

    async def save_snapshot(
        self,
        owner: "str",
        session_id: "str",
        snapshot: "SessionSnapshot",
        *,
        expected_revision: "int | None" = None,
    ) -> "SessionSnapshot":
        """Buffer snapshot writes in memory with optimistic revision checks until flush."""
        key = (owner, session_id)
        async with self.lock(owner, session_id):
            buffered = self._buffer.get(key)
            if buffered is not None:
                current_revision = buffered.revision
            else:
                backing_snap = await self._load_backing_snapshot(owner, session_id)
                if backing_snap is not None:
                    self._baseline_revisions[key] = backing_snap.revision
                    current_revision = backing_snap.revision + self._revision_offsets.get(key, 0)
                else:
                    self._baseline_revisions[key] = 0
                    self._revision_offsets.pop(key, None)
                    current_revision = 0

            if expected_revision is not None and expected_revision != current_revision:
                msg = (
                    f"Session revision conflict for ({owner!r}, {session_id!r}): "
                    f"expected {expected_revision}, actual {current_revision}"
                )
                raise SessionRevisionConflictError(msg)

            if key not in self._expected_revisions and expected_revision is not None:
                self._expected_revisions[key] = self._baseline_revisions[key]

            session_state, app_updates, user_updates, temp_updates = _extract_scoped_updates(snapshot)
            if temp_updates:
                self._temp_states.setdefault(key, {}).update(temp_updates)
            if app_updates:
                self._session_app_deltas.setdefault(key, {}).update(app_updates)
            if user_updates:
                self._session_user_deltas.setdefault(key, {}).update(user_updates)

            next_revision = current_revision + 1
            record = _SessionRecord(
                messages=list(snapshot.messages),
                state=session_state,
                revision=next_revision,
                turn_checkpoints=list(snapshot.turn_checkpoints),
            )
            self._buffer[key] = record
            self._dirty.add(key)

            app_state, user_state = await self._effective_scoped_states(owner)
            return SessionSnapshot(
                messages=list(record.messages),
                state=dict(record.state),
                app_state=app_state,
                user_state=user_state,
                revision=next_revision,
                turn_checkpoints=list(record.turn_checkpoints),
            )

    async def rewind(
        self,
        owner: "str",
        session_id: "str",
        *,
        to_index: "int | None" = None,
        turns: "int" = 1,
    ) -> "list[AgentMessage] | None":
        """Rewind buffered or persisted messages to `to_index` or back `turns` boundaries."""
        return await _rewind_session_store(self, owner, session_id, to_index=to_index, turns=turns)

    async def flush(self, owner: "str", session_id: "str") -> "None":
        """Flush buffered mutations for `(owner, session_id)` to the backing store."""
        key = (owner, session_id)
        async with self.lock(owner, session_id):
            if key not in self._dirty:
                return
            record = self._buffer.get(key)
            if record is None:
                self._dirty.discard(key)
                return

            expected_revision = self._expected_revisions.get(key)
            app_delta = self._session_app_deltas.get(key, {})
            user_delta = self._session_user_deltas.get(key, {})

            saver = getattr(self._backing, "save_snapshot", None)
            if callable(saver):
                payload = SessionSnapshot(
                    messages=list(record.messages),
                    state=dict(record.state),
                    app_state=dict(app_delta),
                    user_state=dict(user_delta),
                    revision=record.revision,
                    turn_checkpoints=list(record.turn_checkpoints),
                )
                persisted = await cast("Any", saver)(owner, session_id, payload, expected_revision=expected_revision)
                persisted_revision = (
                    persisted.revision
                    if isinstance(persisted, SessionSnapshot)
                    else self._baseline_revisions.get(key, 0) + 1
                )
            else:
                await self._backing.save(owner, session_id, record.messages)
                persisted_revision = 1

            self._revision_offsets[key] = record.revision - persisted_revision
            self._dirty.discard(key)
            self._buffer.pop(key, None)
            self._baseline_revisions.pop(key, None)
            self._expected_revisions.pop(key, None)
            self._session_app_deltas.pop(key, None)
            self._session_user_deltas.pop(key, None)

    async def flush_all(self) -> "None":
        """Flush all buffered dirty sessions to the backing store."""
        for owner, session_id in list(self._dirty):
            await self.flush(owner, session_id)

    def discard(self, owner: "str", session_id: "str") -> "None":
        """Discard un-flushed buffered mutations and temp state for `(owner, session_id)`."""
        key = (owner, session_id)
        self._dirty.discard(key)
        self._buffer.pop(key, None)
        self._baseline_revisions.pop(key, None)
        self._expected_revisions.pop(key, None)
        self._session_app_deltas.pop(key, None)
        self._session_user_deltas.pop(key, None)
        self._temp_states.pop(key, None)

    async def delete(self, owner: "str", session_id: "str") -> "None":
        """Discard buffered mutations and delete `(owner, session_id)` from backing store if supported."""
        self.discard(owner, session_id)
        self._revision_offsets.pop((owner, session_id), None)
        deleter = getattr(self._backing, "delete", None)
        if callable(deleter):
            await cast("Any", deleter)(owner, session_id)

"""Unit tests for MemorySessionStore, LitestarStoreSessionStore, and BufferedSessionStore."""

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.agent.sessions import (
    ANONYMOUS_OWNER,
    APP_STATE_PREFIX,
    TEMP_STATE_PREFIX,
    USER_STATE_PREFIX,
    BufferedSessionStore,
    LitestarStoreSessionStore,
    MemorySessionStore,
    SessionRevisionConflictError,
    SessionSnapshot,
    SessionStateError,
    SessionStore,
    partition_scoped_state,
)
from litestar_mcp.agent.spec import AgentMessage
from litestar_mcp.core.serialization import encode_json


class _RecordingLitestarStore(MemoryStore):
    """MemoryStore subclass recording `set` calls and TTLs for verification."""

    def __init__(self) -> None:
        super().__init__()
        self.set_calls: list[tuple[str, int | None]] = []

    async def set(self, key: str, value: str | bytes, expires_in: int | Any = None) -> None:
        self.set_calls.append((key, expires_in if isinstance(expires_in, int) else None))
        await super().set(key, value, expires_in=expires_in)


class _MinimalThreeMethodStore:
    """Minimal 3-method SessionStore implementation without snapshot extensions."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], list[AgentMessage]] = {}
        self.save_count = 0
        self.mutex = anyio.Lock()

    @asynccontextmanager
    async def lock(self, owner: str, session_id: str) -> AsyncIterator[None]:
        async with self.mutex:
            yield

    async def load(self, owner: str, session_id: str) -> list[AgentMessage] | None:
        msgs = self.data.get((owner, session_id))
        return list(msgs) if msgs is not None else None

    async def save(self, owner: str, session_id: str, messages: Sequence[AgentMessage]) -> None:
        self.save_count += 1
        self.data[(owner, session_id)] = list(messages)


def _make_snapshot_store(kind: str) -> MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore:
    if kind == "memory":
        return MemorySessionStore(ttl_seconds=3600.0)
    if kind == "litestar_store":
        return LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    if kind == "buffered_memory":
        return BufferedSessionStore(MemorySessionStore(ttl_seconds=3600.0))
    if kind == "buffered_litestar":
        return BufferedSessionStore(LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600))
    msg = f"Unknown store kind: {kind}"
    raise ValueError(msg)


@pytest.fixture(params=["memory", "litestar_store"])
def session_store(request: Any) -> SessionStore:
    """Fixture providing parameterized SessionStore instances."""
    if request.param == "memory":
        return MemorySessionStore(ttl_seconds=3600.0)
    return LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)


@pytest.fixture(params=["memory", "litestar_store", "buffered_memory", "buffered_litestar"])
def snapshot_store(request: Any) -> MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore:
    """Fixture providing parameterized snapshot-capable session stores."""
    return _make_snapshot_store(request.param)


@pytest.mark.anyio
async def test_session_store_round_trip(session_store: SessionStore) -> None:
    """SessionStore saves and loads conversation messages accurately."""
    messages = [
        AgentMessage(role="user", content="hello"),
        AgentMessage(role="assistant", content="world", agent_name="bot"),
    ]
    await session_store.save("tenant1:user1", "sess-1", messages)
    loaded = await session_store.load("tenant1:user1", "sess-1")
    assert loaded == messages

    missing = await session_store.load("tenant1:user1", "nonexistent")
    assert missing is None


@pytest.mark.anyio
async def test_session_store_owner_isolation(session_store: SessionStore) -> None:
    """SessionStore isolates sessions between different owners and anonymous users."""
    messages = [AgentMessage(role="user", content="secret")]
    await session_store.save("user-a", "shared-id", messages)

    loaded_a = await session_store.load("user-a", "shared-id")
    loaded_b = await session_store.load("user-b", "shared-id")
    loaded_anon = await session_store.load(ANONYMOUS_OWNER, "shared-id")

    assert loaded_a == messages
    assert loaded_b is None
    assert loaded_anon is None


@pytest.mark.anyio
async def test_session_store_lock_is_per_session(session_store: SessionStore) -> None:
    """SessionStore locks allow concurrent non-blocking acquisition across distinct session IDs."""
    sess_a_acquired = anyio.Event()
    sess_b_acquired = anyio.Event()
    entered: set[str] = set()

    async def _hold_sess_a() -> None:
        async with session_store.lock("user-1", "sess-a"):
            entered.add("sess-a")
            sess_a_acquired.set()
            await sess_b_acquired.wait()

    async def _acquire_sess_b() -> None:
        await sess_a_acquired.wait()
        async with session_store.lock("user-1", "sess-b"):
            entered.add("sess-b")
            sess_b_acquired.set()

    with anyio.fail_after(1.0):
        async with anyio.create_task_group() as tg:
            tg.start_soon(_hold_sess_a)
            tg.start_soon(_acquire_sess_b)

    assert entered == {"sess-a", "sess-b"}


@pytest.mark.anyio
async def test_memory_session_store_lru_eviction() -> None:
    """MemorySessionStore evicts oldest accessed session when capacity is reached."""
    store = MemorySessionStore(max_sessions=2)
    m1 = [AgentMessage(role="user", content="first")]
    m2 = [AgentMessage(role="user", content="second")]
    m3 = [AgentMessage(role="user", content="third")]

    await store.save("o", "s1", m1)
    await store.save("o", "s2", m2)

    await store.load("o", "s1")

    await store.save("o", "s3", m3)

    assert await store.load("o", "s2") is None
    assert await store.load("o", "s1") == m1
    assert await store.load("o", "s3") == m3


@pytest.mark.anyio
async def test_memory_session_store_ttl_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """MemorySessionStore expires sessions when current time exceeds TTL."""
    current_time = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: current_time)

    store = MemorySessionStore(ttl_seconds=30.0)
    messages = [AgentMessage(role="user", content="expiring")]
    await store.save("o", "s1", messages)

    assert await store.load("o", "s1") == messages

    current_time += 31.0
    assert await store.load("o", "s1") is None


@pytest.mark.anyio
async def test_memory_session_store_refcounted_lock_cleanup_and_eviction_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MemorySessionStore releases idle locks immediately and keeps active locks across eviction."""
    current_time = 1000.0
    store = MemorySessionStore(max_sessions=1, ttl_seconds=10.0)
    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: current_time)
        async with store.lock("alice", "sess-1"):
            assert ("alice", "sess-1") in store._locks
            await store.save("alice", "sess-1", [AgentMessage(role="user", content="hi")])
        assert ("alice", "sess-1") not in store._locks

    active = 0
    max_active = 0
    first_entered = anyio.Event()
    second_started = anyio.Event()

    async def _first() -> None:
        nonlocal active, max_active
        async with store.lock("alice", "sess-1"):
            active += 1
            max_active = max(max_active, active)
            first_entered.set()
            await second_started.wait()
            with monkeypatch.context() as mp:
                mp.setattr(time, "monotonic", lambda: current_time)
                await store.save("bob", "sess-2", [AgentMessage(role="user", content="evict")])
                mp.setattr(time, "monotonic", lambda: current_time + 20.0)
                await store.load("alice", "sess-1")
            await anyio.sleep(0.02)
            active -= 1

    async def _second() -> None:
        nonlocal active, max_active
        await first_entered.wait()
        second_started.set()
        async with store.lock("alice", "sess-1"):
            active += 1
            max_active = max(max_active, active)
            active -= 1

    async with anyio.create_task_group() as tg:
        tg.start_soon(_first)
        tg.start_soon(_second)

    assert max_active == 1
    assert ("alice", "sess-1") not in store._locks


@pytest.mark.anyio
async def test_litestar_store_session_owner_does_not_alias_user_state() -> None:
    store = LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    await store.save_snapshot("alice", "s1", SessionSnapshot(user_state={"role": "editor"}))
    assert await store.load("user_state", "alice") is None
    messages = [AgentMessage(role="user", content="hello")]
    await store.save("user_state", "alice", messages)
    assert await store.load("user_state", "alice") == messages
    snapshot = await store.load_snapshot("alice", "s1")
    assert snapshot is not None
    assert snapshot.user_state == {"role": "editor"}


@pytest.mark.anyio
async def test_litestar_store_session_key_percent_encodes_colons() -> None:
    """LitestarStoreSessionStore percent-encodes owner and session_id to prevent colon collisions."""
    store = LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    m1 = [AgentMessage(role="user", content="from a:b")]
    m2 = [AgentMessage(role="user", content="from a")]
    await store.save("a:b", "c", m1)
    await store.save("a", "b:c", m2)

    assert await store.load("a:b", "c") == m1
    assert await store.load("a", "b:c") == m2
    async with store.lock("a:b", "c"):
        assert len(store._locks) == 1
    assert store._locks == {}


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_session_store_delete_is_owner_scoped_and_idempotent(backend: str) -> None:
    """Deleting removes one owner's session history, leaves other owners intact, and is idempotent."""
    store: MemorySessionStore | LitestarStoreSessionStore = (
        MemorySessionStore(ttl_seconds=3600.0)
        if backend == "memory"
        else LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    )
    alice_msgs = [AgentMessage(role="user", content="alice")]
    bob_msgs = [AgentMessage(role="user", content="bob")]
    await store.save("alice", "shared", alice_msgs)
    await store.save("bob", "shared", bob_msgs)

    await store.delete("alice", "shared")
    assert await store.load("alice", "shared") is None
    assert await store.load("bob", "shared") == bob_msgs

    await store.delete("alice", "shared")
    await store.delete("alice", "missing-session")
    assert await store.load("bob", "shared") == bob_msgs


@pytest.mark.parametrize(
    ("raw_state", "expected_session", "expected_app", "expected_user"),
    [
        ({}, {}, {}, {}),
        (
            {
                "turn": 1,
                f"{APP_STATE_PREFIX}theme": "dark",
                f"{USER_STATE_PREFIX}lang": "en",
                f"{TEMP_STATE_PREFIX}scratch": "ephemeral",
            },
            {"turn": 1},
            {"theme": "dark"},
            {"lang": "en"},
        ),
        (
            {
                f"{TEMP_STATE_PREFIX}a": 1,
                f"{TEMP_STATE_PREFIX}b": None,
                "local": [1, 2],
            },
            {"local": [1, 2]},
            {},
            {},
        ),
    ],
)
def test_partition_scoped_state(
    raw_state: dict[str, Any],
    expected_session: dict[str, Any],
    expected_app: dict[str, Any],
    expected_user: dict[str, Any],
) -> None:
    """partition_scoped_state separates session, app, and user state while dropping temp keys."""
    session_state, app_state, user_state = partition_scoped_state(raw_state)
    assert session_state == expected_session
    assert app_state == expected_app
    assert user_state == expected_user


@pytest.mark.anyio
async def test_snapshot_scoped_state_sharing_and_temp_exclusion(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
) -> None:
    """app:* shares across owners, user:* isolates per owner across sessions, and temp:* never persists."""
    alice_msgs = [AgentMessage(role="user", content="hi")]
    bob_msgs = [AgentMessage(role="user", content="hey")]

    saved_alice = await snapshot_store.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(
            messages=alice_msgs,
            state={
                "step": 1,
                "app:model": "gemini",
                "user:locale": "en-US",
                "temp:token": "secret-ephemeral",
            },
            app_state={"temp:leaked": "drop-me"},
            user_state={"temp:user_ephemeral": "drop-me"},
        ),
    )
    assert saved_alice.state == {"step": 1}
    assert saved_alice.app_state == {"model": "gemini"}
    assert saved_alice.user_state == {"locale": "en-US"}
    assert saved_alice.revision == 1

    saved_alice_s2 = await snapshot_store.save_snapshot(
        "alice",
        "s2",
        SessionSnapshot(
            messages=alice_msgs,
            state={"user:tz": "UTC"},
        ),
    )
    assert saved_alice_s2.app_state == {"model": "gemini"}
    assert saved_alice_s2.user_state == {"locale": "en-US", "tz": "UTC"}

    saved_bob = await snapshot_store.save_snapshot(
        "bob",
        "s1",
        SessionSnapshot(
            messages=bob_msgs,
            state={"step": 9, "user:locale": "fr-FR"},
        ),
    )
    assert saved_bob.app_state == {"model": "gemini"}
    assert saved_bob.user_state == {"locale": "fr-FR"}

    reloaded_alice = await snapshot_store.load_snapshot("alice", "s1")
    reloaded_bob = await snapshot_store.load_snapshot("bob", "s1")
    reloaded_anon = await snapshot_store.load_snapshot(ANONYMOUS_OWNER, "s1")

    assert reloaded_alice is not None
    assert reloaded_alice.state == {"step": 1}
    assert reloaded_alice.app_state == {"model": "gemini"}
    assert reloaded_alice.user_state == {"locale": "en-US", "tz": "UTC"}

    assert reloaded_bob is not None
    assert reloaded_bob.state == {"step": 9}
    assert reloaded_bob.app_state == {"model": "gemini"}
    assert reloaded_bob.user_state == {"locale": "fr-FR"}
    assert reloaded_anon is None


@pytest.mark.anyio
async def test_snapshot_optimistic_revision_and_conflict(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
) -> None:
    """save_snapshot increments revision and raises SessionRevisionConflictError on stale expected_revision."""
    with pytest.raises(SessionRevisionConflictError) as missing_exc:
        await snapshot_store.save_snapshot(
            "alice",
            "missing",
            SessionSnapshot(messages=[AgentMessage(role="user", content="first")]),
            expected_revision=1,
        )
    assert isinstance(missing_exc.value, SessionStateError)

    first = await snapshot_store.save_snapshot(
        "alice",
        "rev-sess",
        SessionSnapshot(messages=[AgentMessage(role="user", content="m1")], state={"v": 1}),
    )
    assert first.revision == 1

    second = await snapshot_store.save_snapshot(
        "alice",
        "rev-sess",
        SessionSnapshot(messages=[AgentMessage(role="user", content="m2")], state={"v": 2}),
        expected_revision=1,
    )
    assert second.revision == 2

    with pytest.raises(SessionRevisionConflictError):
        await snapshot_store.save_snapshot(
            "alice",
            "rev-sess",
            SessionSnapshot(messages=[AgentMessage(role="user", content="stale")], state={"v": 99}),
            expected_revision=1,
        )

    current = await snapshot_store.load_snapshot("alice", "rev-sess")
    assert current is not None
    assert current.revision == 2
    assert current.state == {"v": 2}


@pytest.mark.anyio
async def test_snapshot_reentrant_lock_inside_save_snapshot(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
) -> None:
    """Calling save_snapshot while already holding the per-session lock does not deadlock."""
    async with snapshot_store.lock("alice", "locked-sess"):
        saved = await snapshot_store.save_snapshot(
            "alice",
            "locked-sess",
            SessionSnapshot(messages=[AgentMessage(role="user", content="inside lock")]),
        )
        assert saved.revision == 1
        rewound = await snapshot_store.rewind("alice", "locked-sess", to_index=0)
        assert rewound == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("turns", "to_index", "explicit_checkpoints", "expected_contents", "expected_checkpoints"),
    [
        (1, None, [0, 2, 4], ["u1", "a1", "u2", "a2"], [0, 2]),
        (2, None, [0, 2, 4], ["u1", "a1"], [0]),
        (3, None, [0, 2, 4], [], []),
        (0, None, [0, 2, 4], ["u1", "a1", "u2", "a2", "u3", "a3"], [0, 2, 4]),
        (1, None, [], ["u1", "a1", "u2", "a2"], [0, 2]),
        (1, 3, [0, 2, 4], ["u1", "a1", "u2"], [0, 2]),
        (1, 2, [0, 2, 4], ["u1", "a1"], [0]),
        (1, 0, [0, 2, 4], [], []),
        (1, 6, [0, 2, 4], ["u1", "a1", "u2", "a2", "u3", "a3"], [0, 2, 4]),
    ],
)
async def test_snapshot_rewind_behavior(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
    turns: int,
    to_index: int | None,
    explicit_checkpoints: list[int],
    expected_contents: list[str],
    expected_checkpoints: list[int],
) -> None:
    """Rewind truncates messages by turns or to_index, trims turn_checkpoints, and bumps revision."""
    messages = [
        AgentMessage(role="user", content="u1"),
        AgentMessage(role="assistant", content="a1"),
        AgentMessage(role="user", content="u2"),
        AgentMessage(role="assistant", content="a2"),
        AgentMessage(role="user", content="u3"),
        AgentMessage(role="assistant", content="a3"),
    ]
    await snapshot_store.save_snapshot(
        "alice",
        "rw-sess",
        SessionSnapshot(messages=messages, turn_checkpoints=explicit_checkpoints),
    )

    updated = await snapshot_store.rewind("alice", "rw-sess", to_index=to_index, turns=turns)
    assert updated is not None
    assert [msg.content for msg in updated] == expected_contents

    snap = await snapshot_store.load_snapshot("alice", "rw-sess")
    assert snap is not None
    assert snap.revision == 2
    assert snap.turn_checkpoints == expected_checkpoints


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("turns", "to_index"),
    [
        (-1, None),
        (1, -1),
        (1, 3),
    ],
)
async def test_snapshot_rewind_validation_errors(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
    turns: int,
    to_index: int | None,
) -> None:
    """Rewind validates negative turns, negative to_index, and out-of-range to_index."""
    await snapshot_store.save_snapshot(
        "alice",
        "val-sess",
        SessionSnapshot(
            messages=[
                AgentMessage(role="user", content="u1"),
                AgentMessage(role="assistant", content="a1"),
            ]
        ),
    )
    with pytest.raises(ValueError):
        await snapshot_store.rewind("alice", "val-sess", to_index=to_index, turns=turns)


@pytest.mark.anyio
async def test_snapshot_rewind_cross_owner_returns_none(
    snapshot_store: MemorySessionStore | LitestarStoreSessionStore | BufferedSessionStore,
) -> None:
    """Cross-owner or missing rewind returns None without mutating or leaking session bounds."""
    messages = [AgentMessage(role="user", content="secret")]
    await snapshot_store.save_snapshot("alice", "owned", SessionSnapshot(messages=messages))

    cross_owner_result = await snapshot_store.rewind("bob", "owned", to_index=999)
    missing_result = await snapshot_store.rewind("alice", "does-not-exist", turns=1)
    assert cross_owner_result is None
    assert missing_result is None

    alice_snap = await snapshot_store.load_snapshot("alice", "owned")
    assert alice_snap is not None
    assert alice_snap.messages == messages
    assert alice_snap.revision == 1


@pytest.mark.anyio
async def test_litestar_store_single_writer_keys_ttl_and_legacy_json() -> None:
    """LitestarStoreSessionStore writes single-writer keys with TTLs and decodes legacy JSON lists."""
    raw_store = _RecordingLitestarStore()
    store = LitestarStoreSessionStore(raw_store, ttl_seconds=120, key_prefix="custom:sess")

    legacy_msgs = [AgentMessage(role="user", content="legacy-hello")]
    await raw_store.set("custom:sess:alice:legacy-1", encode_json(legacy_msgs), expires_in=120)

    legacy_snap = await store.load_snapshot("alice", "legacy-1")
    assert legacy_snap is not None
    assert legacy_snap.messages == legacy_msgs
    assert legacy_snap.revision == 1

    upgraded = await store.save_snapshot(
        "alice",
        "legacy-1",
        SessionSnapshot(
            messages=[*legacy_msgs, AgentMessage(role="assistant", content="hi")],
            state={"app:env": "prod", "user:role": "admin", "temp:ephemeral": "skip", "local": 42},
        ),
        expected_revision=1,
    )
    assert upgraded.revision == 2
    assert upgraded.state == {"local": 42}
    assert upgraded.app_state == {"env": "prod"}
    assert upgraded.user_state == {"role": "admin"}

    assert ("custom:sess:app_state", 120) in raw_store.set_calls
    assert ("custom:sess:state:user:alice", 120) in raw_store.set_calls
    assert ("custom:sess:alice:legacy-1", 120) in raw_store.set_calls

    raw_app = await raw_store.get("custom:sess:app_state")
    assert raw_app is not None
    assert b"ephemeral" not in raw_app
    raw_sess = await raw_store.get("custom:sess:alice:legacy-1")
    assert raw_sess is not None
    assert b"ephemeral" not in raw_sess


@pytest.mark.anyio
@pytest.mark.parametrize("backing_kind", ["memory", "litestar_store"])
async def test_buffered_session_store_defers_flush_and_isolates_owners(backing_kind: str) -> None:
    """BufferedSessionStore buffers writes and temp state until flush/flush_all while isolating owners."""
    backing: MemorySessionStore | LitestarStoreSessionStore = (
        MemorySessionStore(ttl_seconds=3600.0)
        if backing_kind == "memory"
        else LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    )
    buffered = BufferedSessionStore(backing)

    await buffered.save("alice", "s1", [AgentMessage(role="user", content="draft-1")])
    await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(
            messages=[AgentMessage(role="user", content="draft-2")],
            state={"step": 2, "app:shared": "yes", "user:pref": "alice-only", "temp:scratch": "tmp"},
        ),
        expected_revision=1,
    )
    buffered.set_temp_state("alice", "s1", "temp:extra", 99)
    buffered.set_temp_state("alice", "s1", {"temp:batch": True})

    await buffered.save_snapshot(
        "bob",
        "s1",
        SessionSnapshot(
            messages=[AgentMessage(role="user", content="bob-draft")],
            state={"user:pref": "bob-only"},
        ),
    )

    backing_alice_before = await backing.load_snapshot("alice", "s1")
    backing_bob_before = await backing.load_snapshot("bob", "s1")
    assert backing_alice_before is None
    assert backing_bob_before is None

    assert buffered.get_temp_state("alice", "s1") == {"temp:scratch": "tmp", "temp:extra": 99, "temp:batch": True}
    assert buffered.get_temp_state("bob", "s1") == {}

    alice_buffered = await buffered.load_snapshot("alice", "s1")
    bob_buffered = await buffered.load_snapshot("bob", "s1")
    assert alice_buffered is not None
    assert alice_buffered.state == {"step": 2}
    assert alice_buffered.app_state == {"shared": "yes"}
    assert alice_buffered.user_state == {"pref": "alice-only"}
    assert bob_buffered is not None
    assert bob_buffered.app_state == {"shared": "yes"}
    assert bob_buffered.user_state == {"pref": "bob-only"}

    await buffered.flush("alice", "s1")
    backing_alice_after = await backing.load_snapshot("alice", "s1")
    backing_bob_still_unflushed = await backing.load_snapshot("bob", "s1")
    assert backing_alice_after is not None
    assert backing_alice_after.messages == [AgentMessage(role="user", content="draft-2")]
    assert backing_alice_after.state == {"step": 2}
    assert backing_alice_after.app_state == {"shared": "yes"}
    assert backing_alice_after.user_state == {"pref": "alice-only"}
    assert backing_bob_still_unflushed is None

    await buffered.flush_all()
    backing_bob_after = await backing.load_snapshot("bob", "s1")
    assert backing_bob_after is not None
    assert backing_bob_after.user_state == {"pref": "bob-only"}


@pytest.mark.anyio
async def test_buffered_session_store_discard_reverts_unflushed_mutations() -> None:
    """Discard reverts un-flushed messages, scoped state deltas, and temp state for one session."""
    backing = MemorySessionStore(ttl_seconds=3600.0)
    await backing.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="committed")], state={"k": "v"}),
    )
    buffered = BufferedSessionStore(backing)

    await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(
            messages=[AgentMessage(role="user", content="uncommitted")],
            state={"k": "dirty", "app:flag": True, "user:u": 1, "temp:t": 2},
        ),
        expected_revision=1,
    )
    buffered.discard("alice", "s1")

    assert buffered.get_temp_state("alice", "s1") == {}
    reverted = await buffered.load_snapshot("alice", "s1")
    assert reverted is not None
    assert reverted.messages == [AgentMessage(role="user", content="committed")]
    assert reverted.state == {"k": "v"}
    assert reverted.app_state == {}
    assert reverted.user_state == {}


@pytest.mark.anyio
async def test_buffered_session_store_flush_detects_external_revision_conflict() -> None:
    """Flush propagates SessionRevisionConflictError when backing advanced externally."""
    backing = MemorySessionStore(ttl_seconds=3600.0)
    await backing.save_snapshot("alice", "s1", SessionSnapshot(messages=[AgentMessage(role="user", content="v1")]))
    buffered = BufferedSessionStore(backing)

    await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="buffered-v2")]),
        expected_revision=1,
    )
    await backing.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="external-v2")]),
        expected_revision=1,
    )

    with pytest.raises(SessionRevisionConflictError):
        await buffered.flush("alice", "s1")


@pytest.mark.anyio
async def test_buffered_session_store_with_minimal_three_method_backing() -> None:
    """BufferedSessionStore works over a minimal 3-method SessionStore backing."""
    backing = _MinimalThreeMethodStore()
    buffered = BufferedSessionStore(backing)

    async with buffered.lock("alice", "s1"):
        await buffered.save("alice", "s1", [AgentMessage(role="user", content="msg1")])
        assert backing.mutex.locked()
    assert backing.save_count == 0
    assert await buffered.load("alice", "s1") == [AgentMessage(role="user", content="msg1")]

    await buffered.flush_all()
    assert backing.save_count == 1
    assert await backing.load("alice", "s1") == [AgentMessage(role="user", content="msg1")]


@pytest.mark.anyio
@pytest.mark.parametrize("backing_kind", ["memory", "litestar_store"])
async def test_buffered_session_store_flush_preserves_revision_continuity(backing_kind: str) -> None:
    """Calling save_snapshot with expected_revision=returned.revision after flush() succeeds cleanly."""
    backing: MemorySessionStore | LitestarStoreSessionStore = (
        MemorySessionStore(ttl_seconds=3600.0)
        if backing_kind == "memory"
        else LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)
    )
    buffered = BufferedSessionStore(backing)

    s1 = await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="v1")], state={"step": 1}),
    )
    assert s1.revision == 1

    s2 = await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="v2")], state={"step": 2}),
        expected_revision=s1.revision,
    )
    assert s2.revision == 2

    await buffered.flush("alice", "s1")

    loaded_after_flush = await buffered.load_snapshot("alice", "s1")
    assert loaded_after_flush is not None
    assert loaded_after_flush.revision == s2.revision

    s3 = await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="v3")], state={"step": 3}),
        expected_revision=s2.revision,
    )
    assert s3.revision == 3

    await buffered.flush("alice", "s1")

    s4 = await buffered.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="v4")], state={"step": 4}),
        expected_revision=s3.revision,
    )
    assert s4.revision == 4

    await buffered.flush("alice", "s1")
    backing_snap = await backing.load_snapshot("alice", "s1")
    assert backing_snap is not None
    await backing.save_snapshot(
        "alice",
        "s1",
        SessionSnapshot(messages=[AgentMessage(role="user", content="external")]),
        expected_revision=backing_snap.revision,
    )
    with pytest.raises(SessionRevisionConflictError):
        await buffered.save_snapshot(
            "alice",
            "s1",
            SessionSnapshot(messages=[AgentMessage(role="user", content="stale")]),
            expected_revision=s4.revision,
        )

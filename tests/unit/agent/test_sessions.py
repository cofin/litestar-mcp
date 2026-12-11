"""Unit tests for MemorySessionStore and LitestarStoreSessionStore implementations."""

import time
from typing import Any

import anyio
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.agent.sessions import (
    ANONYMOUS_OWNER,
    LitestarStoreSessionStore,
    MemorySessionStore,
    SessionStore,
)
from litestar_mcp.agent.spec import AgentMessage


@pytest.fixture(params=["memory", "litestar_store"])
def session_store(request: Any) -> SessionStore:
    """Fixture providing parameterized SessionStore instances."""
    if request.param == "memory":
        return MemorySessionStore(ttl_seconds=3600.0)
    return LitestarStoreSessionStore(MemoryStore(), ttl_seconds=3600)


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
    """SessionStore locks are independent across different session IDs."""
    async with session_store.lock("user-1", "sess-a"), session_store.lock("user-1", "sess-b"):
        pass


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

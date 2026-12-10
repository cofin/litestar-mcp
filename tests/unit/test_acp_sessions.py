"""Unit tests for owner-isolated ACPSessionMetadata and ACPSessionIndex."""

from typing import Any

import msgspec
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError, SessionInfo
from litestar_mcp.acp.sessions import ACPSessionIndex
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER, MemorySessionStore
from litestar_mcp.agent.spec import AgentMessage


def _make_index(
    backend: str,
    *,
    ttl_seconds: int = 3600,
    max_sessions_per_owner: int = 256,
) -> tuple[ACPSessionIndex, MemoryStore | None]:
    """Construct an `ACPSessionIndex` for the requested test backend."""
    if backend == "memory":
        return ACPSessionIndex(
            store=None,
            ttl_seconds=ttl_seconds,
            max_sessions_per_owner=max_sessions_per_owner,
        ), None
    store = MemoryStore()
    return ACPSessionIndex(
        store=store,
        ttl_seconds=ttl_seconds,
        max_sessions_per_owner=max_sessions_per_owner,
    ), store


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_lifecycle_crud(backend: str) -> None:
    """Create, get, update, to_session_info, and delete persist cleanly across backends."""
    index, _ = _make_index(backend)

    created = await index.create(
        "alice",
        cwd="/workspace/app",
        mode_id="planner",
        config_values={"model": "gemini-2.5-flash"},
        title="Initial Session",
    )
    assert created.owner == "alice"
    assert created.cwd == "/workspace/app"
    assert created.mode_id == "planner"
    assert created.config_values == {"model": "gemini-2.5-flash"}
    assert created.title == "Initial Session"
    assert created.created_at == created.updated_at

    info = created.to_session_info()
    assert info == SessionInfo(
        session_id=created.session_id,
        cwd="/workspace/app",
        title="Initial Session",
        updated_at=created.updated_at,
    )

    loaded = await index.get("alice", created.session_id)
    assert loaded == created

    modified = msgspec.structs.replace(
        created,
        title="Renamed Session",
        mode_id="coder",
        config_values={"model": "gemini-2.5-pro"},
    )
    updated = await index.update(modified)
    assert updated.title == "Renamed Session"
    assert updated.mode_id == "coder"
    assert updated.config_values == {"model": "gemini-2.5-pro"}
    assert updated.updated_at > created.updated_at

    reloaded = await index.get("alice", created.session_id)
    assert reloaded == updated

    assert await index.delete("alice", created.session_id) is True
    assert await index.delete("alice", created.session_id) is False
    assert await index.get("alice", created.session_id) is None

    remaining, next_cursor = await index.list_sessions("alice")
    assert remaining == []
    assert next_cursor is None


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
@pytest.mark.parametrize("intruder", ["owner-b", ANONYMOUS_OWNER, ""])
async def test_acp_session_index_owner_isolation(backend: str, intruder: str) -> None:
    """Another owner or anonymous caller cannot view, list, fork, or delete owner A's session."""
    index, _ = _make_index(backend)
    sessions = MemorySessionStore()

    created = await index.create("owner-a", cwd="/workspace/a", title="Secret")
    await sessions.save("owner-a", created.session_id, [AgentMessage(role="user", content="private")])

    assert await index.get(intruder, created.session_id) is None
    items, cursor = await index.list_sessions(intruder)
    assert items == []
    assert cursor is None
    with pytest.raises(ACPError) as exc_info:
        await index.fork(intruder, created.session_id, sessions)
    assert exc_info.value.code == ACP_RESOURCE_NOT_FOUND
    assert await index.delete(intruder, created.session_id) is False

    still_present = await index.get("owner-a", created.session_id)
    assert still_present == created


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_colon_key_isolation(backend: str) -> None:
    """Percent-encoded keys prevent collisions when owner and session_id contain colons."""
    index, _ = _make_index(backend)

    first = await index.create("a:b", session_id="c", cwd="/first")
    second = await index.create("a", session_id="b:c", cwd="/second")

    assert await index.get("a:b", "c") == first
    assert await index.get("a", "b:c") == second
    assert await index.get("a:b", "b:c") is None
    assert await index.get("a", "c") is None


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_filtering_and_pagination(backend: str) -> None:
    """Listing filters by cwd when non-empty and paginates stably without duplicates."""
    index, _ = _make_index(backend)

    cwds = ["/repo/alpha", "/repo/beta", "/repo/alpha", "/repo/beta", "/repo/alpha"]
    created_ids: list[str] = []
    for idx, cwd in enumerate(cwds):
        meta = await index.create("alice", cwd=cwd, title=f"session-{idx}")
        created_ids.append(meta.session_id)

    collected_all: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        page, cursor = await index.list_sessions("alice", cursor=cursor, limit=2)
        pages += 1
        collected_all.extend(item.session_id for item in page)
        if cursor is None:
            break

    assert pages == 3
    assert len(collected_all) == 5
    assert len(set(collected_all)) == 5
    assert collected_all == list(reversed(created_ids))

    unfiltered_empty_cwd, _ = await index.list_sessions("alice", cwd="", limit=10)
    assert [item.session_id for item in unfiltered_empty_cwd] == collected_all

    alpha_page_1, alpha_cursor = await index.list_sessions("alice", cwd="/repo/alpha", limit=2)
    assert len(alpha_page_1) == 2
    assert all(item.cwd == "/repo/alpha" for item in alpha_page_1)
    assert alpha_cursor is not None

    alpha_page_2, alpha_cursor_2 = await index.list_sessions(
        "alice",
        cwd="/repo/alpha",
        cursor=alpha_cursor,
        limit=2,
    )
    assert len(alpha_page_2) == 1
    assert alpha_page_2[0].cwd == "/repo/alpha"
    assert alpha_cursor_2 is None

    alpha_ids = [item.session_id for item in (*alpha_page_1, *alpha_page_2)]
    assert alpha_ids == [created_ids[4], created_ids[2], created_ids[0]]

    beta_items, beta_cursor = await index.list_sessions("alice", cwd="/repo/beta", limit=2)
    assert beta_cursor is None
    assert [item.session_id for item in beta_items] == [created_ids[3], created_ids[1]]


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_fork_copies_history_independently(backend: str) -> None:
    """Fork creates a distinct session with copied AgentMessage history isolated from source."""
    index, _ = _make_index(backend)
    sessions = MemorySessionStore()

    source = await index.create(
        "alice",
        cwd="/workspace/original",
        mode_id="reviewer",
        config_values={"depth": "thorough"},
        title="Source",
    )
    source_history = [
        AgentMessage(role="user", content="Review this diff"),
        AgentMessage(role="assistant", content="Looks clean", agent_name="reviewer"),
    ]
    await sessions.save("alice", source.session_id, source_history)

    forked = await index.fork("alice", source.session_id, sessions, cwd="/workspace/forked")
    assert forked.session_id != source.session_id
    assert forked.owner == "alice"
    assert forked.cwd == "/workspace/forked"
    assert forked.mode_id == "reviewer"
    assert forked.config_values == {"depth": "thorough"}
    assert forked.title == "Source"

    forked_history = await sessions.load("alice", forked.session_id)
    assert forked_history == source_history

    assert forked_history is not None
    await sessions.save(
        "alice",
        forked.session_id,
        [*forked_history, AgentMessage(role="user", content="Follow-up in fork")],
    )
    source_after = await sessions.load("alice", source.session_id)
    forked_after = await sessions.load("alice", forked.session_id)
    assert source_after == source_history
    assert forked_after is not None
    assert len(forked_after) == 3

    forked_default_cwd = await index.fork("alice", source.session_id, sessions)
    assert forked_default_cwd.cwd == "/workspace/original"


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_max_sessions_per_owner_evicts_oldest(backend: str) -> None:
    """Exceeding max_sessions_per_owner evicts the oldest session from metadata and index."""
    index, _ = _make_index(backend, max_sessions_per_owner=2)

    s1 = await index.create("alice", session_id="s1", cwd="/w")
    s2 = await index.create("alice", session_id="s2", cwd="/w")
    await index.update(msgspec.structs.replace(s1, title="touched"))
    s3 = await index.create("alice", session_id="s3", cwd="/w")

    assert await index.get("alice", s2.session_id) is None
    assert await index.get("alice", s1.session_id) is not None
    assert await index.get("alice", s3.session_id) is not None

    listed, _ = await index.list_sessions("alice", limit=10)
    assert [item.session_id for item in listed] == ["s3", "s1"]


@pytest.mark.anyio
async def test_acp_session_index_prunes_expired_store_entries() -> None:
    """Listing prunes expired metadata keys that vanished from the underlying Litestar Store."""
    index, store = _make_index("litestar_store")
    assert store is not None

    s1 = await index.create("alice", session_id="live-1", cwd="/w")
    s2 = await index.create("alice", session_id="expired-2", cwd="/w")

    await store.delete(f"litestar_mcp:acp:meta:alice:{s2.session_id}")

    listed, cursor = await index.list_sessions("alice", limit=10)
    assert cursor is None
    assert [item.session_id for item in listed] == [s1.session_id]

    raw_index = await store.get("litestar_mcp:acp:index:alice")
    assert raw_index is not None
    assert b"expired-2" not in raw_index


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ttl_seconds": 0},
        {"ttl_seconds": -10},
        {"ttl_seconds": True},
        {"max_sessions_per_owner": 0},
        {"max_sessions_per_owner": -1},
        {"max_sessions_per_owner": False},
    ],
)
def test_acp_session_index_invalid_init_args_raise_value_error(kwargs: dict[str, Any]) -> None:
    """Invalid TTL or capacity arguments raise ValueError."""
    with pytest.raises(ValueError):
        ACPSessionIndex(**kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize("cursor", ["not-base64!!!", "bm90LWFuLWludA==", "LTE="])
async def test_acp_session_index_invalid_cursor_raises_value_error(cursor: str) -> None:
    """Malformed or negative pagination cursors raise ValueError."""
    index = ACPSessionIndex()
    with pytest.raises(ValueError, match="Invalid pagination cursor"):
        await index.list_sessions("alice", cursor=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [0, -5, True])
async def test_acp_session_index_invalid_limit_raises_value_error(limit: Any) -> None:
    """Non-positive or boolean page limits raise ValueError."""
    index = ACPSessionIndex()
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await index.list_sessions("alice", limit=limit)


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_update_if_exists_does_not_resurrect_deleted_session(backend: str) -> None:
    """update_if_exists returns None and leaves a deleted session absent instead of resurrecting it."""
    index, _ = _make_index(backend)
    created = await index.create("alice", cwd="/work")
    assert await index.delete("alice", created.session_id) is True

    result = await index.update_if_exists(created)
    assert result is None
    assert await index.get("alice", created.session_id) is None
    items, _ = await index.list_sessions("alice")
    assert items == []


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "litestar_store"])
async def test_acp_session_index_on_evict_callback_runs_on_overflow(backend: str) -> None:
    """on_evict fires with (owner, evicted_session_id) when max_sessions_per_owner overflows."""
    evicted: list[tuple[str, str]] = []

    async def _record_evict(owner: str, session_id: str) -> None:
        evicted.append((owner, session_id))

    store = None if backend == "memory" else MemoryStore()
    index = ACPSessionIndex(store=store, max_sessions_per_owner=2, on_evict=_record_evict)

    await index.create("alice", session_id="s1", cwd="/w")
    await index.create("alice", session_id="s2", cwd="/w")
    assert evicted == []

    await index.create("alice", session_id="s3", cwd="/w")
    assert evicted == [("alice", "s1")]

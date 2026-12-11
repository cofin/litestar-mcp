"""Unit tests for MCP Tasks extension and MCPTaskStore."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.core._cursor import encode_cursor
from litestar_mcp.core.jsonrpc import JSONRPCError
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.config import MCPConfig, MCPTaskConfig
from litestar_mcp.mcp.tasks import MCPTaskStore, TaskLookupError, TaskStateError


def test_mcp_task_config_validation() -> None:
    """MCPTaskConfig validates non-negative TTL and positive poll interval."""
    cfg = MCPConfig(tasks=MCPTaskConfig(poll_interval_ms=500))
    assert isinstance(cfg.tasks, MCPTaskConfig)
    assert cfg.tasks.poll_interval_ms == 500

    with pytest.raises(ValueError, match="default_ttl_ms must be non-negative"):
        MCPTaskConfig(default_ttl_ms=-1)

    with pytest.raises(ValueError, match="max_ttl_ms must be greater than or equal to default_ttl_ms"):
        MCPTaskConfig(default_ttl_ms=1000, max_ttl_ms=500)

    with pytest.raises(ValueError, match="poll_interval_ms must be positive"):
        MCPTaskConfig(poll_interval_ms=0)


@pytest.mark.anyio
async def test_mcp_task_store_lifecycle() -> None:
    """MCPTaskStore supports task creation, input requirement, updates, and cancellation."""
    store = MCPTaskStore()

    record = await store.create(owner_id="user-1")
    assert record.status == "working"
    assert record.owner_id == "user-1"

    paused = await store.require_input(
        record.task_id,
        input_requests={"confirm": {"type": "boolean"}},
        request_state="awaiting_confirmation",
    )
    assert paused.status == "input_required"
    assert paused.request_state == "awaiting_confirmation"

    await store.update(record.task_id, owner_id="user-1", input_responses={"confirm": True})
    resumed = await store.get(record.task_id, owner_id="user-1")
    assert resumed.status == "working"

    received_input = await store.wait_for_input(record.task_id)
    assert received_input == {"confirm": True}

    await store.cancel(record.task_id, owner_id="user-1")
    cancelled = await store.mark_cancelled(record.task_id)
    assert cancelled.status == "cancelled"


@pytest.mark.parametrize("bad_max", [0, -1, True, False])
def test_max_tasks_per_owner_rejects_non_positive_or_bool(bad_max: Any) -> None:
    """MCPTaskConfig and MCPTaskStore reject non-positive or boolean max_tasks_per_owner."""
    with pytest.raises(ValueError, match="max_tasks_per_owner"):
        MCPTaskConfig(max_tasks_per_owner=bad_max)
    with pytest.raises(ValueError, match="max_tasks_per_owner"):
        MCPTaskStore(max_tasks_per_owner=bad_max)


@pytest.mark.parametrize(
    "bad_completions",
    ["bad", b"bad", bytearray(b"bad"), 123, [123], [SimpleNamespace(handler="nope")]],
)
def test_mcp_config_rejects_invalid_completions(bad_completions: Any) -> None:
    """MCPConfig rejects non-sequence, string/bytes, or non-callable completions."""
    with pytest.raises(ValueError, match="completions"):
        MCPConfig(completions=bad_completions)


def test_mcp_config_normalizes_valid_completions() -> None:
    """MCPConfig normalizes callables and handler-bearing objects to a tuple."""

    def _fn(ctx: Any) -> list[str]:
        return []

    reg = SimpleNamespace(handler=_fn)
    cfg = MCPConfig(completions=[_fn, reg])
    assert isinstance(cfg.completions, tuple)
    assert cfg.completions == (_fn, reg)


@pytest.mark.anyio
async def test_mcp_task_store_owner_isolation_and_newest_first_order() -> None:
    """list_tasks isolates None, literal 'anonymous', special characters, and named owners."""
    store = MCPTaskStore()
    anon_1 = await store.create(owner_id=None)
    anon_2 = await store.create(owner_id=None)
    literal_anon = await store.create(owner_id="anonymous")
    alice_1 = await store.create(owner_id="alice")
    alice_2 = await store.create(owner_id="alice")
    bob_1 = await store.create(owner_id="bob")
    special_1 = await store.create(owner_id="org:alice/1%20 user")

    anon_tasks, anon_cursor = await store.list_tasks(None)
    assert anon_cursor is None
    assert [t.task_id for t in anon_tasks] == [anon_2.task_id, anon_1.task_id]

    lit_tasks, lit_cursor = await store.list_tasks("anonymous")
    assert lit_cursor is None
    assert [t.task_id for t in lit_tasks] == [literal_anon.task_id]

    alice_tasks, alice_cursor = await store.list_tasks("alice")
    assert alice_cursor is None
    assert [t.task_id for t in alice_tasks] == [alice_2.task_id, alice_1.task_id]

    bob_tasks, bob_cursor = await store.list_tasks("bob")
    assert bob_cursor is None
    assert [t.task_id for t in bob_tasks] == [bob_1.task_id]

    special_tasks, special_cursor = await store.list_tasks("org:alice/1%20 user")
    assert special_cursor is None
    assert [t.task_id for t in special_tasks] == [special_1.task_id]


@pytest.mark.anyio
async def test_mcp_task_store_pagination_and_past_end_cursor() -> None:
    """list_tasks paginates newest-first with opaque cursors and returns empty past end."""
    store = MCPTaskStore()
    t1 = await store.create("alice")
    t2 = await store.create("alice")
    t3 = await store.create("alice")
    t4 = await store.create("alice")
    t5 = await store.create("alice")

    page_1, cursor_1 = await store.list_tasks("alice", limit=2)
    assert [t.task_id for t in page_1] == [t5.task_id, t4.task_id]
    assert cursor_1 is not None

    page_2, cursor_2 = await store.list_tasks("alice", cursor=cursor_1, limit=2)
    assert [t.task_id for t in page_2] == [t3.task_id, t2.task_id]
    assert cursor_2 is not None

    page_3, cursor_3 = await store.list_tasks("alice", cursor=cursor_2, limit=2)
    assert [t.task_id for t in page_3] == [t1.task_id]
    assert cursor_3 is None

    empty_page, past_end_cursor = await store.list_tasks("alice", cursor=encode_cursor(10), limit=2)
    assert empty_page == []
    assert past_end_cursor is None


@pytest.mark.parametrize("bad_cursor", ["not-base64!!!", "LTE=", "bm90LWFuLWludA=="])
@pytest.mark.anyio
async def test_mcp_task_store_list_tasks_rejects_invalid_cursor(bad_cursor: str) -> None:
    """list_tasks rejects malformed or negative cursors with ValueError."""
    store = MCPTaskStore()
    with pytest.raises(ValueError, match="Invalid cursor"):
        await store.list_tasks("alice", cursor=bad_cursor)


@pytest.mark.parametrize("bad_limit", [0, -5, True])
@pytest.mark.anyio
async def test_mcp_task_store_list_tasks_rejects_invalid_limit(bad_limit: Any) -> None:
    """list_tasks rejects non-positive or boolean limits with ValueError."""
    store = MCPTaskStore()
    with pytest.raises(ValueError, match="limit"):
        await store.list_tasks("alice", limit=bad_limit)


@pytest.mark.anyio
async def test_mcp_task_store_concurrent_create_retains_all_indexed_tasks() -> None:
    """Concurrent creates for one owner retain every task ID via per-owner locking."""
    store = MCPTaskStore()
    created = await asyncio.gather(*(store.create("alice") for _ in range(20)))
    listed, next_cursor = await store.list_tasks("alice", limit=50)
    assert next_cursor is None
    assert len(listed) == 20
    assert {t.task_id for t in listed} == {t.task_id for t in created}


@pytest.mark.anyio
async def test_mcp_task_store_lazy_expiry_pruning() -> None:
    """list_tasks omits expired tasks, prunes stale IDs, and deletes empty index keys."""
    backend = MemoryStore()
    store = MCPTaskStore(store=backend, max_ttl_ms=0)
    t1 = await store.create("alice")
    t2 = await store.create("alice")
    t3 = await store.create("alice")

    await backend.delete(f"mcp-task:{t2.task_id}")
    listed, cursor = await store.list_tasks("alice")
    assert cursor is None
    assert [t.task_id for t in listed] == [t3.task_id, t1.task_id]

    raw_index = await backend.get("mcp-task-index:owner:alice")
    assert raw_index is not None
    assert decode_json(raw_index, target_type=list[str]) == [t3.task_id, t1.task_id]

    await backend.delete(f"mcp-task:{t1.task_id}")
    await backend.delete(f"mcp-task:{t3.task_id}")
    remaining, final_cursor = await store.list_tasks("alice")
    assert remaining == []
    assert final_cursor is None
    assert await backend.get("mcp-task-index:owner:alice") is None


@pytest.mark.anyio
async def test_mcp_task_store_cap_eviction_keeps_newest() -> None:
    """max_tasks_per_owner retains only the newest task identifiers in the owner index."""
    store = MCPTaskStore(max_tasks_per_owner=3)
    created = [await store.create("alice") for _ in range(5)]
    listed, cursor = await store.list_tasks("alice", limit=10)
    assert cursor is None
    assert [t.task_id for t in listed] == [
        created[4].task_id,
        created[3].task_id,
        created[2].task_id,
    ]


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "cancelled"])
@pytest.mark.anyio
async def test_mcp_task_store_get_result_returns_terminal_records(terminal_status: str) -> None:
    """get_result returns completed, failed, and cancelled task records for the owner."""
    store = MCPTaskStore()
    record = await store.create("alice")
    if terminal_status == "completed":
        await store.complete(record.task_id, {"content": [{"type": "text", "text": "ok"}], "isError": False})
    elif terminal_status == "failed":
        await store.fail(record.task_id, JSONRPCError(code=-32000, message="boom"))
    else:
        await store.mark_cancelled(record.task_id)

    fetched = await store.get_result(record.task_id, "alice")
    assert fetched.status == terminal_status
    assert fetched.task_id == record.task_id


@pytest.mark.parametrize("active_status", ["working", "input_required"])
@pytest.mark.anyio
async def test_mcp_task_store_get_result_rejects_non_terminal_records(active_status: str) -> None:
    """get_result raises TaskStateError for working and input_required tasks."""
    store = MCPTaskStore()
    record = await store.create("alice")
    if active_status == "input_required":
        await store.require_input(record.task_id, {"confirm": {"type": "boolean"}}, "state-1")

    with pytest.raises(TaskStateError, match=f"Task is not completed \\(status={active_status}\\)"):
        await store.get_result(record.task_id, "alice")


@pytest.mark.anyio
async def test_mcp_task_store_get_result_rejects_foreign_owner_and_unknown_id() -> None:
    """get_result raises TaskLookupError for foreign owners or missing task IDs."""
    store = MCPTaskStore()
    record = await store.create("alice")
    await store.complete(record.task_id, {"content": [], "isError": False})

    with pytest.raises(TaskLookupError, match="Task not found"):
        await store.get_result(record.task_id, "bob")

    with pytest.raises(TaskLookupError, match="Task not found"):
        await store.get_result("does-not-exist", "alice")


@pytest.mark.parametrize(("max_ttl_ms", "expected_expires_in"), [(0, 1), (1, 1), (1000, 1), (1001, 2)])
def test_mcp_task_store_index_expires_in_always_bounded(max_ttl_ms: int, expected_expires_in: int) -> None:
    """_index_expires_in always returns a positive integer TTL even when max_ttl_ms is 0."""
    store = MCPTaskStore(max_ttl_ms=max_ttl_ms)
    assert store._index_expires_in() == expected_expires_in

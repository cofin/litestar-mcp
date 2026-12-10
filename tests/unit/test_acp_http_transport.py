"""Unit tests for ACP Streamable HTTP connection manager and SSE fan-out."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from litestar_mcp.acp.http_transport import (
    ACP_CONNECTION_ID_HEADER,
    ACP_SESSION_ID_HEADER,
    ACPHTTPConnection,
    ACPHTTPConnectionManager,
)
from litestar_mcp.acp.models import (
    ACP_REQUEST_CANCELLED,
    ACP_RESOURCE_NOT_FOUND,
    ACPError,
    ClientCapabilities,
    SessionUpdateNotification,
)
from litestar_mcp.acp.service import ACPConnectionState
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.core.sse import StreamLimitExceeded

if TYPE_CHECKING:
    from litestar_mcp.acp.connection import ACPPeer


class _MockSubscriber:
    """In-memory mock ChannelsPlugin subscriber."""

    def __init__(self, queue: asyncio.Queue[Any]) -> None:
        self._queue = queue

    async def iter_events(self) -> AsyncGenerator[Any, None]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item


class _PublishOnlyChannelsPlugin:
    """Mock ChannelsPlugin exposing only publish (no wait_published)."""

    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue[Any]]] = {}
        self.published: list[tuple[str, Any]] = []

    @contextlib.asynccontextmanager
    async def start_subscription(self, channel: str) -> AsyncGenerator[_MockSubscriber, None]:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self._queues.setdefault(channel, []).append(queue)
        try:
            yield _MockSubscriber(queue)
        finally:
            self._queues.get(channel, []).remove(queue)

    async def publish(self, data: Any, *, channels: str) -> None:
        self.published.append((channels, data))
        for queue in tuple(self._queues.get(channels, ())):
            await queue.put(data)


class _MockChannelsPlugin(_PublishOnlyChannelsPlugin):
    """In-memory mock ChannelsPlugin supporting wait_published."""

    wait_published = _PublishOnlyChannelsPlugin.publish


def test_http_transport_header_constants() -> None:
    assert ACP_CONNECTION_ID_HEADER == "Acp-Connection-Id"
    assert ACP_SESSION_ID_HEADER == "Acp-Session-Id"


@pytest.mark.parametrize(
    ("kwargs", "expected_field"),
    [
        ({"max_connections": 0}, "max_connections"),
        ({"max_connections": -1}, "max_connections"),
        ({"max_connections": True}, "max_connections"),
        ({"connection_ttl_seconds": 0}, "connection_ttl_seconds"),
        ({"connection_ttl_seconds": False}, "connection_ttl_seconds"),
        ({"queue_capacity": 0}, "queue_capacity"),
        ({"max_pending_rpc": 0}, "max_pending_rpc"),
        ({"max_streams_per_connection": 0}, "max_streams_per_connection"),
        ({"rpc_timeout_seconds": 0}, "rpc_timeout_seconds"),
        ({"rpc_timeout_seconds": float("nan")}, "rpc_timeout_seconds"),
        ({"rpc_timeout_seconds": float("inf")}, "rpc_timeout_seconds"),
        ({"rpc_timeout_seconds": True}, "rpc_timeout_seconds"),
    ],
)
def test_manager_rejects_invalid_limits(kwargs: dict[str, Any], expected_field: str) -> None:
    with pytest.raises(ValueError, match=expected_field):
        ACPHTTPConnectionManager(**kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize("use_explicit_state", [False, True])
async def test_create_connection_preserves_state_across_get_connection(use_explicit_state: bool) -> None:
    manager = ACPHTTPConnectionManager()
    initial_state = ACPConnectionState(owner="alice", initialized=True) if use_explicit_state else None

    conn = await manager.create_connection(owner_id="alice", state=initial_state)
    assert isinstance(conn, ACPHTTPConnection)
    peer: ACPPeer = conn
    assert peer is conn
    assert isinstance(conn.state, ACPConnectionState)
    assert conn.owner_id == "alice"
    assert conn.state.owner == "alice"
    assert conn.state.initialized is use_explicit_state
    assert manager.active_connection_count == 1

    conn.state.initialized = True
    conn.state.client_capabilities = ClientCapabilities(terminal=True)
    cancel_event = anyio.Event()
    conn.state.active_cancels["sess-1"] = cancel_event

    fetched = await manager.get_connection(conn.connection_id, owner_id="alice")
    assert fetched is conn
    assert fetched is not None
    assert fetched.state.initialized is True
    assert fetched.state.client_capabilities.terminal is True
    assert fetched.state.active_cancels["sess-1"] is cancel_event

    assert await manager.bind_session(conn.connection_id, "sess-1", owner_id="alice") is True
    assert await manager.bind_session(conn.connection_id, "", owner_id="alice") is False
    assert "sess-1" in conn.session_ids
    await manager.close_all()


@pytest.mark.anyio
@pytest.mark.parametrize("lookup_owner", ["bob", "anonymous"])
async def test_owner_isolation_hides_connections_identically_to_missing(lookup_owner: str) -> None:
    manager = ACPHTTPConnectionManager()
    conn = await manager.create_connection(owner_id="alice")

    assert await manager.get_connection(conn.connection_id, owner_id=lookup_owner) is None
    assert await manager.get_connection("nonexistent-id", owner_id=lookup_owner) is None

    assert await manager.bind_session(conn.connection_id, "sess-1", owner_id=lookup_owner) is False
    assert await manager.bind_session("nonexistent-id", "sess-1", owner_id=lookup_owner) is False

    assert await manager.close_connection(conn.connection_id, owner_id=lookup_owner) is False
    assert await manager.close_connection("nonexistent-id", owner_id=lookup_owner) is False

    with pytest.raises(ACPError) as wrong_owner_exc:
        await manager.open_sse_stream(conn.connection_id, owner_id=lookup_owner)
    with pytest.raises(ACPError) as missing_exc:
        await manager.open_sse_stream("nonexistent-id", owner_id=lookup_owner)

    assert wrong_owner_exc.value.code == ACP_RESOURCE_NOT_FOUND
    assert missing_exc.value.code == ACP_RESOURCE_NOT_FOUND
    assert wrong_owner_exc.value.message == missing_exc.value.message
    assert await manager.get_connection(conn.connection_id, owner_id="alice") is conn
    await manager.close_all()


@pytest.mark.anyio
@pytest.mark.parametrize("trigger", ["get_connection", "create_connection"])
async def test_ttl_expiry_evicts_idle_connections(trigger: str) -> None:
    manager = ACPHTTPConnectionManager(max_connections=1, connection_ttl_seconds=10)
    conn = await manager.create_connection(owner_id="alice")
    cancel_event = anyio.Event()
    conn.state.active_cancels["sess-expired"] = cancel_event
    conn.last_seen_at -= 20.0

    if trigger == "get_connection":
        assert await manager.get_connection(conn.connection_id, owner_id="alice") is None
        assert manager.active_connection_count == 0
    else:
        replacement = await manager.create_connection(owner_id="bob")
        assert replacement.connection_id != conn.connection_id
        assert manager.active_connection_count == 1

    assert conn.closed is True
    assert cancel_event.is_set() is True
    await manager.close_all()


@pytest.mark.anyio
async def test_max_connections_raises_stream_limit_exceeded() -> None:
    manager = ACPHTTPConnectionManager(max_connections=2)
    await manager.create_connection(owner_id="alice")
    await manager.create_connection(owner_id="bob")

    with pytest.raises(StreamLimitExceeded):
        await manager.create_connection(owner_id="charlie")

    await manager.close_all()


@pytest.mark.anyio
async def test_sse_delivery_and_close_connection_cancels_turns() -> None:
    manager = ACPHTTPConnectionManager()
    conn = await manager.create_connection(owner_id="alice")
    cancel_event = anyio.Event()
    conn.state.active_cancels["sess-1"] = cancel_event

    _stream_id, stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    async def consume() -> list[dict[str, Any]]:
        return [frame async for frame in stream]

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)

    await conn.send_notification(
        "session/update",
        SessionUpdateNotification(session_id="sess-1", update={"sessionUpdate": "agent_message_chunk"}),
    )
    await conn.send_notification("session/update", {"sessionId": "sess-1", "update": {"sessionUpdate": "done"}})
    await asyncio.sleep(0)

    assert await manager.close_connection(conn.connection_id, owner_id="alice") is True
    received = await asyncio.wait_for(consumer, timeout=1.0)

    assert conn.closed is True
    assert cancel_event.is_set() is True
    assert received == [
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "sess-1", "update": {"sessionUpdate": "agent_message_chunk"}},
        },
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "sess-1", "update": {"sessionUpdate": "done"}},
        },
    ]

    with pytest.raises(ACPError) as notif_exc:
        await conn.send_notification("session/update", {})
    assert notif_exc.value.code == ACP_REQUEST_CANCELLED

    with pytest.raises(ACPError) as req_exc:
        await conn.send_request("fs/read_text_file", {"path": "a.txt"})
    assert req_exc.value.code == ACP_REQUEST_CANCELLED


@pytest.mark.anyio
async def test_close_all_terminates_all_connections_and_streams() -> None:
    manager = ACPHTTPConnectionManager()
    conn_a = await manager.create_connection(owner_id="alice")
    conn_b = await manager.create_connection(owner_id="bob")
    _, stream_a = await manager.open_sse_stream(conn_a.connection_id, owner_id="alice")
    _, stream_b = await manager.open_sse_stream(conn_b.connection_id, owner_id="bob")

    async def drain(gen: AsyncGenerator[dict[str, Any], None]) -> list[dict[str, Any]]:
        return [item async for item in gen]

    task_a = asyncio.create_task(drain(stream_a))
    task_b = asyncio.create_task(drain(stream_b))
    await asyncio.sleep(0)

    await manager.close_all()

    assert await asyncio.wait_for(task_a, timeout=1.0) == []
    assert await asyncio.wait_for(task_b, timeout=1.0) == []
    assert conn_a.closed is True
    assert conn_b.closed is True
    assert manager.active_connection_count == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response_body", "expected_result", "expected_error_code"),
    [
        ({"result": {"content": "hello"}}, {"content": "hello"}, None),
        ({"error": {"code": -32002, "message": "File missing", "data": {"path": "a.txt"}}}, None, -32002),
        ({"error": "non-dict-error"}, None, INTERNAL_ERROR),
    ],
)
async def test_outbound_rpc_correlation_result_and_error(
    response_body: dict[str, Any],
    expected_result: Any,
    expected_error_code: int | None,
) -> None:
    manager = ACPHTTPConnectionManager()
    conn = await manager.create_connection(owner_id="alice")
    _, stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    rpc_task = asyncio.create_task(conn.send_request("fs/read_text_file", {"path": "a.txt"}, timeout=2.0))
    frame = await asyncio.wait_for(stream.__anext__(), timeout=1.0)
    assert frame["jsonrpc"] == "2.0"
    assert frame["method"] == "fs/read_text_file"
    assert frame["params"] == {"path": "a.txt"}
    req_id = frame["id"]
    assert isinstance(req_id, str)
    assert req_id in conn.pending_rpc

    matched = conn.resolve_response({"jsonrpc": "2.0", "id": req_id, **response_body})
    assert matched is True

    if expected_error_code is None:
        assert await rpc_task == expected_result
    else:
        with pytest.raises(ACPError) as exc_info:
            await rpc_task
        assert exc_info.value.code == expected_error_code

    assert conn.pending_rpc == {}
    await stream.aclose()
    await manager.close_all()


@pytest.mark.anyio
@pytest.mark.parametrize("bad_id", [None, True, False, "unknown-id", 999])
async def test_resolve_response_ignores_invalid_or_unknown_ids(bad_id: Any) -> None:
    manager = ACPHTTPConnectionManager()
    conn = await manager.create_connection(owner_id="alice")
    assert conn.resolve_response({"jsonrpc": "2.0", "id": bad_id, "result": {}}) is False
    await manager.close_all()


@pytest.mark.anyio
async def test_outbound_rpc_timeout_and_capacity_enforcement() -> None:
    manager = ACPHTTPConnectionManager(max_pending_rpc=1, rpc_timeout_seconds=0.05)
    conn = await manager.create_connection(owner_id="alice")

    first_task = asyncio.create_task(conn.send_request("session/request_permission", {"id": "1"}, timeout=1.0))
    await asyncio.sleep(0)
    assert len(conn.pending_rpc) == 1

    with pytest.raises(RuntimeError, match="max_pending_rpc"):
        await conn.send_request("session/request_permission", {"id": "2"}, timeout=1.0)

    req_id = next(iter(conn.pending_rpc))
    assert conn.resolve_response({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": "selected"}}) is True
    assert await first_task == {"outcome": "selected"}
    assert conn.pending_rpc == {}

    with pytest.raises(TimeoutError):
        await conn.send_request("session/request_permission", {"id": "3"}, timeout=0.02)

    assert conn.pending_rpc == {}
    await manager.close_all()


@pytest.mark.anyio
async def test_slow_sse_consumer_evicted_on_queue_full_without_blocking_fast_stream() -> None:
    manager = ACPHTTPConnectionManager(queue_capacity=2)
    conn = await manager.create_connection(owner_id="alice")

    _, slow_stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")
    _, fast_stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    async def consume_fast() -> list[dict[str, Any]]:
        return [frame async for frame in fast_stream]

    fast_task = asyncio.create_task(consume_fast())
    await asyncio.sleep(0)

    for index in range(4):
        await conn.send_notification("session/update", {"seq": index})
        await asyncio.sleep(0)

    slow_received = [frame async for frame in slow_stream]
    assert len(slow_received) == 2

    await manager.close_connection(conn.connection_id, owner_id="alice")
    fast_received = await asyncio.wait_for(fast_task, timeout=1.0)
    assert [frame["params"]["seq"] for frame in fast_received] == [0, 1, 2, 3]


@pytest.mark.anyio
@pytest.mark.parametrize("publish_mode", ["wait_published", "publish_only"])
async def test_channels_broker_publishes_envelope_and_delivers_locally(publish_mode: str) -> None:
    broker: _MockChannelsPlugin | _PublishOnlyChannelsPlugin = (
        _MockChannelsPlugin() if publish_mode == "wait_published" else _PublishOnlyChannelsPlugin()
    )
    manager = ACPHTTPConnectionManager(channels=broker)
    assert manager.channels is broker
    manager.start()
    await asyncio.sleep(0)

    conn = await manager.create_connection(owner_id="alice")
    _, stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    await conn.send_notification("session/update", {"delta": "hi"})
    frame = await asyncio.wait_for(stream.__anext__(), timeout=1.0)

    assert frame == {"jsonrpc": "2.0", "method": "session/update", "params": {"delta": "hi"}}
    assert len(broker.published) == 1
    channel_name, raw_envelope = broker.published[0]
    assert channel_name == "litestar-acp-http"
    decoded_envelope = decode_json(raw_envelope)
    assert decoded_envelope == {
        "connection_id": conn.connection_id,
        "payload": {"jsonrpc": "2.0", "method": "session/update", "params": {"delta": "hi"}},
    }

    await stream.aclose()
    await manager.close_all()


@pytest.mark.anyio
async def test_open_sse_stream_enforces_max_streams_per_connection() -> None:
    """open_sse_stream raises StreamLimitExceeded once max_streams_per_connection is reached."""
    manager = ACPHTTPConnectionManager(max_streams_per_connection=1)
    conn = await manager.create_connection(owner_id="alice")
    _, first_stream = await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    with pytest.raises(StreamLimitExceeded, match="max_streams_per_connection=1"):
        await manager.open_sse_stream(conn.connection_id, owner_id="alice")

    await first_stream.aclose()
    await manager.close_all()

"""Unit tests for queued agent chat controller and Litestar Channels streaming bridge."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

pytest.importorskip("litestar_queues")

from litestar import Litestar, Request
from litestar.channels import ChannelsPlugin
from litestar.channels.backends.memory import MemoryChannelsBackend
from litestar.testing import AsyncTestClient

from litestar_mcp._compat import make_provider
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core.serialization import decode_json, to_json
from litestar_mcp.queues.bridge import (
    QueuedAgentChatController,
    agent_turn_channel,
    emit_agent_frame,
)
from litestar_mcp.queues.tasks import QueuedTurnManager


@pytest.mark.parametrize(
    ("turn_id", "owner", "expected"),
    [
        ("turn-1", None, "litestar_mcp:agent:turn-1"),
        ("turn-1", "anonymous", "litestar_mcp:agent:anonymous:turn-1"),
        ("turn-1", "acme:alice", "litestar_mcp:agent:acme%3Aalice:turn-1"),
        ("turn-1", "a:b", "litestar_mcp:agent:a%3Ab:turn-1"),
    ],
)
def test_agent_turn_channel_scopes_owner(turn_id: str, owner: str | None, expected: str) -> None:
    """agent_turn_channel percent-encodes owner when supplied."""
    assert agent_turn_channel(turn_id, owner=owner) == expected


@pytest.mark.anyio
async def test_emit_agent_frame_with_wait_published_and_sync_publish_fallback() -> None:
    """emit_agent_frame prefers wait_published, falls back to sync/async publish, and works with real ChannelsPlugin."""
    mock_channels = AsyncMock()
    frame = AgentStreamFrame(
        event_type="delta",
        text="Hello world",
        turn_id="turn-99",
        seq=1,
    )
    await emit_agent_frame(mock_channels, "turn-99", frame, owner="acme:alice", seq=42)
    mock_channels.wait_published.assert_awaited_once()
    args, kwargs = mock_channels.wait_published.await_args
    assert kwargs["channels"] == ["litestar_mcp:agent:acme%3Aalice:turn-99"]
    assert '"seq":42' in args[0]
    assert "Hello world" in args[0]

    sync_calls: list[tuple[Any, list[str]]] = []

    class _SyncOnlyChannels:
        def publish(self, data: Any, *, channels: list[str]) -> None:
            sync_calls.append((data, channels))

    await emit_agent_frame(_SyncOnlyChannels(), "turn-99", frame, seq=7)
    assert len(sync_calls) == 1
    assert sync_calls[0][1] == ["litestar_mcp:agent:turn-99"]

    real_channels = ChannelsPlugin(
        backend=MemoryChannelsBackend(history=10),
        arbitrary_channels_allowed=True,
    )
    async with real_channels:
        await emit_agent_frame(real_channels, "turn-real", frame, owner="default:u1", seq=3)
        topic = agent_turn_channel("turn-real", owner="default:u1")
        async with real_channels.start_subscription([topic], history=10) as subscriber:
            raw = await anext(subscriber.iter_events())
            decoded = decode_json(raw, target_type=AgentStreamFrame)
            assert decoded.seq == 3
            assert decoded.text == "Hello world"


@pytest.mark.anyio
async def test_queued_agent_chat_controller_enqueue_generates_turn_id_and_rejects_client_turn_id() -> None:
    """QueuedAgentChatController generates turn_id server-side and rejects caller-supplied turn_id."""
    mock_queue_service = AsyncMock()
    manager = QueuedTurnManager(queue_service=mock_queue_service)

    app = Litestar(
        route_handlers=[QueuedAgentChatController],
        dependencies={
            "turn_manager": make_provider(lambda: manager, key="turn_manager", scope="handler", sync_to_thread=False)
        },
    )

    async with AsyncTestClient(app=app) as client:
        rejected = await client.post(
            "/agent/turns",
            json={"session_id": "sess-xyz", "turn_id": "turn-xyz", "user_message": "Do work"},
        )
        assert rejected.status_code == 400

        res = await client.post(
            "/agent/turns",
            json={"session_id": "sess-xyz", "user_message": "Do work"},
        )
        assert res.status_code == 202
        body = res.json()
        assert body["session_id"] == "sess-xyz"
        assert body["turn_id"]
        assert body["stream_url"] == f"/agent/turns/{body['turn_id']}/stream"
        mock_queue_service.enqueue.assert_awaited_once()


@pytest.mark.anyio
async def test_queued_agent_chat_controller_stream_scopes_owner_and_skips_malformed() -> None:
    """QueuedAgentChatController subscribes to owner-scoped channel and skips malformed payloads."""
    subscribed_channels: list[list[str]] = []

    class FakeSubscriber:
        async def iter_events(self) -> AsyncIterator[str]:
            yield "not-valid-json{"
            f1 = AgentStreamFrame(event_type="delta", text="chunk 1", turn_id="t1", seq=1)
            f2 = AgentStreamFrame(event_type="complete", text="done", turn_id="t1", seq=2)
            yield to_json(f1, as_bytes=False)
            yield to_json(f2, as_bytes=False)

    class FakeChannels:
        """Mock channels service providing subscription context manager."""

        @asynccontextmanager
        async def start_subscription(
            self,
            channels: list[str],
            history: int = 1000,
        ) -> AsyncIterator[FakeSubscriber]:
            """Yield fake subscriber instance."""
            subscribed_channels.append(list(channels))
            yield FakeSubscriber()

    async def inject_user(request: Request[Any, Any, Any]) -> None:
        uid = request.headers.get("X-User")
        if uid:
            request.scope["user"] = {"id": uid}

    app = Litestar(
        route_handlers=[QueuedAgentChatController],
        before_request=inject_user,
        dependencies={
            "turn_manager": make_provider(QueuedTurnManager, key="turn_manager", scope="handler", sync_to_thread=False),
            "channels": make_provider(FakeChannels, key="channels", scope="handler", sync_to_thread=False),
        },
    )

    async with AsyncTestClient(app=app) as client:
        res_anon = await client.get("/agent/turns/t1/stream")
        assert res_anon.status_code == 200
        assert "chunk 1" in res_anon.text
        assert "done" in res_anon.text

        res_alice = await client.get("/agent/turns/t1/stream", headers={"X-User": "alice"})
        assert res_alice.status_code == 200

    assert subscribed_channels == [
        ["litestar_mcp:agent:anonymous:t1"],
        ["litestar_mcp:agent:default%3Aalice:t1"],
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("allow_dynamic", "expected_dynamic"),
    [
        (False, None),
        (True, {"region": "us-central1"}),
    ],
)
async def test_enqueue_turn_extracts_dict_principal_and_dynamic_context_opt_in(
    allow_dynamic: bool,
    expected_dynamic: dict[str, str] | None,
) -> None:
    """QueuedAgentChatController.enqueue_turn preserves principal fields and gates dynamic_context."""
    mock_queue_service = AsyncMock()
    manager = QueuedTurnManager(queue_service=mock_queue_service)

    class _ConfiguredQueuedController(QueuedAgentChatController):
        allow_client_dynamic_context = allow_dynamic

    async def inject_principal(request: Request[Any, Any, Any]) -> None:
        request.scope["user"] = {"id": 0, "roles": ["admin"], "scopes": ["read"]}
        request.state.tenant_id = "acme"

    app = Litestar(
        route_handlers=[_ConfiguredQueuedController],
        dependencies={
            "turn_manager": make_provider(lambda: manager, key="turn_manager", scope="handler", sync_to_thread=False)
        },
        before_request=inject_principal,
    )

    async with AsyncTestClient(app=app) as client:
        res = await client.post(
            "/agent/turns",
            json={
                "session_id": "sess-dict",
                "user_message": "Run with dict user",
                "dynamic_context": {"region": "us-central1"},
            },
        )
        assert res.status_code == 202
        mock_queue_service.enqueue.assert_awaited_once()
        envelope = mock_queue_service.enqueue.await_args.kwargs["envelope"]
        assert envelope["dynamic_context"] == expected_dynamic
        assert envelope["principal"] == {
            "user_id": "0",
            "tenant": "acme",
            "roles": ["admin"],
            "scopes": ["read"],
        }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("last_event_id", "expected_present", "expected_absent"),
    [
        ("1", ("chunk 2", "done"), ("chunk 1",)),
        ("2", ("done",), ("chunk 1", "chunk 2")),
        ("3", (), ("chunk 1", "chunk 2", "done")),
        ("99", (), ("chunk 1", "chunk 2", "done")),
        ("invalid", ("chunk 1", "chunk 2", "done"), ()),
        ("-5", ("chunk 1", "chunk 2", "done"), ()),
    ],
)
async def test_stream_turn_resumes_after_last_event_id(
    last_event_id: str,
    expected_present: tuple[str, ...],
    expected_absent: tuple[str, ...],
) -> None:
    """QueuedAgentChatController.stream_turn skips frames up to Last-Event-ID and ends on terminal seq."""

    class FakeSubscriber:
        async def iter_events(self) -> AsyncIterator[str]:
            f1 = AgentStreamFrame(event_type="delta", text="chunk 1", turn_id="t1", seq=1)
            f2 = AgentStreamFrame(event_type="delta", text="chunk 2", turn_id="t1", seq=2)
            f3 = AgentStreamFrame(event_type="complete", text="done", turn_id="t1", seq=3)
            yield to_json(f1, as_bytes=False)
            yield to_json(f2, as_bytes=False)
            yield to_json(f3, as_bytes=False)
            await anyio.sleep(10.0)

    class FakeChannels:
        @asynccontextmanager
        async def start_subscription(
            self,
            channels: list[str],
            history: int = 1000,
        ) -> AsyncIterator[FakeSubscriber]:
            yield FakeSubscriber()

    app = Litestar(
        route_handlers=[QueuedAgentChatController],
        dependencies={
            "turn_manager": make_provider(QueuedTurnManager, key="turn_manager", scope="handler", sync_to_thread=False),
            "channels": make_provider(FakeChannels, key="channels", scope="handler", sync_to_thread=False),
        },
    )

    with anyio.fail_after(2.0):
        async with AsyncTestClient(app=app) as client:
            res = await client.get("/agent/turns/t1/stream", headers={"Last-Event-ID": last_event_id})
            assert res.status_code == 200
            text = res.text
            assert all(token in text for token in expected_present)
            assert all(token not in text for token in expected_absent)


@pytest.mark.anyio
async def test_stream_turn_idle_ping_preserves_live_subscriber() -> None:
    """Idle ping timeout yields a ping frame without cancelling the underlying subscriber generator."""

    class DelayedSubscriber:
        async def iter_events(self) -> AsyncIterator[str]:
            await anyio.sleep(0.08)
            yield to_json(AgentStreamFrame(event_type="delta", text="after-ping", turn_id="t1", seq=1), as_bytes=False)
            yield to_json(AgentStreamFrame(event_type="complete", text="done", turn_id="t1", seq=2), as_bytes=False)

    class FakeChannels:
        @asynccontextmanager
        async def start_subscription(
            self,
            channels: list[str],
            history: int = 1000,
        ) -> AsyncIterator[DelayedSubscriber]:
            yield DelayedSubscriber()

    class _FastPingController(QueuedAgentChatController):
        ping_interval = 0.025

    app = Litestar(
        route_handlers=[_FastPingController],
        dependencies={
            "turn_manager": make_provider(QueuedTurnManager, key="turn_manager", scope="handler", sync_to_thread=False),
            "channels": make_provider(FakeChannels, key="channels", scope="handler", sync_to_thread=False),
        },
    )

    async with AsyncTestClient(app=app) as client:
        res = await client.get("/agent/turns/t1/stream")
        assert res.status_code == 200
        assert "event: ping" in res.text
        assert "after-ping" in res.text
        assert "done" in res.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scope_user", "scope_auth", "expected_user_id", "expected_owner_segment"),
    [
        ("alice", None, "alice", "default%3Aalice"),
        ({"user_id": "alice"}, None, "alice", "default%3Aalice"),
        ({"id": "42", "user_id": "alice"}, None, "42", "default%3A42"),
        ({"email": "a@example.com"}, {"sub": "alice"}, None, "anonymous"),
        (None, {"sub": "alice"}, "alice", "default%3Aalice"),
        ({"id": True}, None, None, "anonymous"),
    ],
)
async def test_enqueue_and_stream_turn_align_owner_channels(
    scope_user: Any,
    scope_auth: Any,
    expected_user_id: str | None,
    expected_owner_segment: str,
) -> None:
    mock_queue_service = AsyncMock()
    manager = QueuedTurnManager(queue_service=mock_queue_service)
    subscribed: list[list[str]] = []

    class FakeSubscriber:
        async def iter_events(self) -> AsyncIterator[str]:
            yield to_json(AgentStreamFrame(event_type="complete", text="done", turn_id="t1", seq=1), as_bytes=False)

    class FakeChannels:
        @asynccontextmanager
        async def start_subscription(
            self,
            channels: list[str],
            history: int = 1000,
        ) -> AsyncIterator[FakeSubscriber]:
            subscribed.append(channels)
            yield FakeSubscriber()

    async def inject(request: Request[Any, Any, Any]) -> None:
        request.scope["user"] = scope_user
        request.scope["auth"] = scope_auth

    app = Litestar(
        route_handlers=[QueuedAgentChatController],
        before_request=inject,
        dependencies={
            "turn_manager": make_provider(lambda: manager, key="turn_manager", scope="handler", sync_to_thread=False),
            "channels": make_provider(FakeChannels, key="channels", scope="handler", sync_to_thread=False),
        },
    )
    async with AsyncTestClient(app=app) as client:
        enqueued = await client.post("/agent/turns", json={"user_message": "hi"})
        assert enqueued.status_code == 202
        turn_id = enqueued.json()["turn_id"]
        envelope = mock_queue_service.enqueue.await_args.kwargs["envelope"]
        assert envelope["principal"]["user_id"] == expected_user_id

        streamed = await client.get(f"/agent/turns/{turn_id}/stream")
        assert streamed.status_code == 200
    assert subscribed == [[f"litestar_mcp:agent:{expected_owner_segment}:{turn_id}"]]

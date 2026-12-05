"""Litestar Channels SSE streaming bridge and QueuedAgentChatController for queued turns."""

import inspect
import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

import anyio
import msgspec
from litestar import Controller, Request, Response, get, post
from litestar.di import NamedDependency
from litestar.exceptions import ImproperlyConfiguredException, SerializationException
from litestar.params import FromPath, JSONBody
from litestar.response import ServerSentEvent
from litestar.response.sse import ServerSentEventMessage
from litestar.status_codes import HTTP_202_ACCEPTED

from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.agent.streaming import TERMINAL_EVENTS, AgentStreamFrame
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT, StreamCleanupMiddleware, start_stream
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.serialization import decode_json, to_json
from litestar_mcp.queues.tasks import PrincipalSnapshot, QueuedTurnManager

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from anyio.streams.memory import MemoryObjectSendStream
    from litestar.types import TypeEncodersMap

_logger = logging.getLogger(__name__)


class QueuedTurnRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Body payload accepted by ``POST /agent/turns`` on ``QueuedAgentChatController``."""

    user_message: str | None = None
    """Primary user prompt text for the queued turn."""
    message: str | None = None
    """Optional alias for ``user_message`` matching ``AgentChatController``."""
    session_id: str | None = None
    """Optional conversation session identifier to resume."""
    agent_name: str = "root"
    """Registered agent runtime name in ``AgentRegistry``."""
    dynamic_context: str | dict[str, Any] | None = None
    """Optional per-turn context prepended when ``allow_client_dynamic_context`` is enabled."""


def agent_turn_channel(turn_id: str, *, owner: str | None = None) -> str:
    """Return the canonical Litestar Channels topic for a queued agent turn."""
    if owner is not None:
        return f"litestar_mcp:agent:{quote(owner, safe='')}:{turn_id}"
    return f"litestar_mcp:agent:{turn_id}"


async def emit_agent_frame(
    channels: Any,
    turn_id: str,
    frame: AgentStreamFrame | dict[str, Any],
    *,
    owner: str | None = None,
    seq: int | None = None,
    type_encoders: "TypeEncodersMap | None" = None,
) -> None:
    """Serialize and publish an AgentStreamFrame to the turn's Litestar Channel.

    Prefers ``channels.wait_published`` when available so synchronous
    ``ChannelsPlugin.publish`` implementations flush reliably before short-lived
    queue jobs finish, falling back to awaiting ``publish`` when it returns an
    awaitable.
    """
    if channels is None:
        return
    if seq is not None and isinstance(frame, AgentStreamFrame):
        frame = msgspec.structs.replace(frame, seq=seq)
    payload = to_json(frame, as_bytes=False, type_encoders=type_encoders)
    channel_name = agent_turn_channel(turn_id, owner=owner)
    if callable(getattr(channels, "wait_published", None)):
        await channels.wait_published(payload, channels=[channel_name])
        return
    outcome = channels.publish(payload, channels=[channel_name])
    if inspect.isawaitable(outcome):
        await outcome


class QueuedAgentChatController(Controller):
    """Litestar controller enqueuing agent turns and streaming frames from Channels."""

    path = "/agent"
    replay_limit: int = 1000
    ping_interval: float = 15.0
    allow_client_dynamic_context: bool = False
    """Whether HTTP callers may provide ``dynamic_context`` prepended to system instructions."""

    @post("/turns", status_code=HTTP_202_ACCEPTED)
    async def enqueue_turn(
        self,
        data: JSONBody[QueuedTurnRequest],
        request: Request[Any, Any, Any],
        turn_manager: NamedDependency[QueuedTurnManager],
    ) -> Response[dict[str, Any]]:
        """Enqueue a background agent turn and return HTTP 202 Accepted with stream URL."""
        session_id = data.session_id or uuid4().hex
        turn_id = uuid4().hex
        user_message = data.user_message if data.user_message is not None else (data.message or "")
        agent_name = data.agent_name or "root"
        dynamic_context = data.dynamic_context if self.allow_client_dynamic_context else None

        ctx = ToolContext.from_connection(request)
        auth = None
        with suppress(Exception):
            auth = request.scope.get("auth") if "auth" in request.scope else getattr(request, "auth", None)
        user_id = _extract_principal_id(ctx.user, ("user_id", "id", "sub", "username", "pk"))
        if user_id is None and auth is not None:
            user_id = _extract_principal_id(auth, ("sub", "user_id", "id", "pk"))

        tenant_str = str(ctx.tenant_id).strip() if ctx.tenant_id is not None else ""
        principal: PrincipalSnapshot | None = None
        if ctx.user is not None or auth is not None or tenant_str or ctx.roles or ctx.scopes:
            principal = PrincipalSnapshot(
                user_id=user_id,
                tenant=tenant_str or None,
                roles=list(ctx.roles),
                scopes=list(ctx.scopes),
            )

        enqueued_turn_id = await turn_manager.enqueue_turn(
            session_id=session_id,
            user_message=user_message,
            turn_id=turn_id,
            agent_name=agent_name,
            dynamic_context=dynamic_context,
            principal=principal,
        )

        return Response(
            content={
                "session_id": session_id,
                "turn_id": enqueued_turn_id,
                "stream_url": f"{self.path}/turns/{enqueued_turn_id}/stream",
            },
            status_code=HTTP_202_ACCEPTED,
        )

    @get(
        "/turns/{turn_id:str}/stream",
        middleware=[StreamCleanupMiddleware()],
    )
    async def stream_turn(
        self,
        turn_id: FromPath[str],
        request: Request[Any, Any, Any],
        channels: NamedDependency[Any | None] = None,
    ) -> ServerSentEvent:
        """Stream real-time SSE frames for a queued agent turn from Litestar Channels.

        The subscription iterator runs in a background producer managed by
        ``StreamCleanupMiddleware`` so idle keep-alive ping timeouts never
        cancel the underlying channel subscriber.
        """
        if channels is None:
            msg = "ChannelsPlugin is required to stream queued agent turns"
            raise ImproperlyConfiguredException(msg)

        encoders = request.route_handler.resolve_type_encoders()
        owner_key = ToolContext.from_connection(request).owner_key() or ANONYMOUS_OWNER
        channel_name = agent_turn_channel(turn_id, owner=owner_key)
        raw_last_event_id = request.headers.get("last-event-id", "").strip()
        try:
            initial_last_seq = max(0, int(raw_last_event_id)) if raw_last_event_id else 0
        except ValueError:
            initial_last_seq = 0

        async def _producer(send: "MemoryObjectSendStream[Any]") -> None:
            async with channels.start_subscription([channel_name], history=self.replay_limit) as subscriber:
                async for raw in subscriber.iter_events():
                    await send.send(raw)

        stream_owner = start_stream(
            request.scope,
            _producer,
            capacity=64,
            cleanup_timeout=DEFAULT_STREAM_CLEANUP_TIMEOUT,
        )

        async def _generator() -> "AsyncIterator[ServerSentEventMessage]":
            last_seq = initial_last_seq
            done = False
            try:
                while not done:
                    raw: Any = None
                    with anyio.move_on_after(self.ping_interval) as idle:
                        try:
                            raw = await stream_owner.receiver.receive()
                        except anyio.EndOfStream:
                            break
                    if idle.cancelled_caught or raw is None:
                        yield ServerSentEventMessage(event="ping", data="")
                        continue

                    try:
                        frame = decode_json(raw, target_type=AgentStreamFrame)
                    except (
                        SerializationException,
                        msgspec.ValidationError,
                        msgspec.DecodeError,
                        ValueError,
                        TypeError,
                    ):
                        _logger.warning("Skipping malformed channel payload for turn %s", turn_id)
                        continue

                    if frame.event_type in TERMINAL_EVENTS:
                        done = True
                    if frame.seq <= last_seq:
                        continue
                    last_seq = frame.seq
                    yield frame.to_sse_message(type_encoders=encoders)
                if not done:
                    with suppress(Exception):
                        await stream_owner.result()
            finally:
                await stream_owner.close()

        return ServerSentEvent(_generator())


def _extract_principal_id(source: Any, keys: tuple[str, ...]) -> str | None:
    """Extract the first non-empty string identifier from a mapping or object, preserving ``0``."""
    if source is None:
        return None
    for key in keys:
        val = source.get(key) if isinstance(source, Mapping) else getattr(source, key, None)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return text
    return None


__all__ = (
    "QueuedAgentChatController",
    "QueuedTurnRequest",
    "agent_turn_channel",
    "emit_agent_frame",
)

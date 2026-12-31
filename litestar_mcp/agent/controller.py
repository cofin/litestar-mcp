"""Litestar controller providing HTTP and SSE streaming endpoints for agents."""

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio
import msgspec
from litestar import Controller, get, post
from litestar.connection import Request  # noqa: TC002
from litestar.di import NamedDependency  # noqa: TC002
from litestar.exceptions import HTTPException, NotFoundException
from litestar.params import FromPath, JSONBody  # noqa: TC002
from litestar.response import ServerSentEvent
from litestar.status_codes import HTTP_200_OK

from litestar_mcp._compat import resolve_handler_type_encoders
from litestar_mcp.agent.guards import BudgetExceededError
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import AgentMessage  # noqa: TC001
from litestar_mcp.agent.streaming import TERMINAL_EVENTS, AgentStreamFrame
from litestar_mcp.core._streaming import (
    DEFAULT_STREAM_CLEANUP_TIMEOUT,
    StreamCleanupMiddleware,
    prefetch_stream,
    start_stream,
)
from litestar_mcp.core.context import ToolContext

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from anyio.streams.memory import MemoryObjectSendStream
    from litestar.response.sse import ServerSentEventMessage

    from litestar_mcp.core._streaming import StreamOwner

__all__ = ("AgentChatController", "ChatRequest", "SessionHistory", "SessionNotFoundError", "TurnResult")


class SessionNotFoundError(NotFoundException):
    """Exception raised when a requested session is not found."""

    def __init__(self, session_id: str) -> None:
        """Initialize with session_id."""
        super().__init__(detail=f"Session {session_id!r} not found")


class ChatRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Body payload for agent chat streaming and turn creation."""

    message: "str"
    """User prompt text for the agent turn."""
    session_id: "str | None" = None
    """Optional existing session identifier to continue a conversation."""
    dynamic_context: "str | None" = None
    """Optional per-turn context prepended to the agent's system instructions."""


class TurnResult(msgspec.Struct, kw_only=True):
    """Aggregated turn result returned by POST /agent/turns."""

    session_id: "str"
    """Identifier of the conversation session for this turn."""
    turn_id: "str"
    """Unique identifier assigned to this turn execution."""
    agent_name: "str"
    """Name of the agent that produced the final turn output."""
    output: "str"
    """Concatenated assistant text output produced during the turn."""
    messages: "list[AgentMessage]"
    """Updated conversation message history after the turn completes."""
    token_usage: "dict[str, int]"
    """Accumulated token usage counts keyed by token category."""


class SessionHistory(msgspec.Struct, kw_only=True):
    """Conversation history payload returned by GET /agent/sessions/{session_id}."""

    session_id: "str"
    """Identifier of the retrieved conversation session."""
    messages: "list[AgentMessage]"
    """Ordered list of messages stored in the session."""


class AgentChatController(Controller):
    """SSE chat, synchronous turns, and owner-scoped history over an injected AgentRuntime."""

    path = "/agent"
    ping_interval: "float" = 15.0
    allow_client_dynamic_context: "bool" = False
    """Whether HTTP callers may provide ``dynamic_context`` prepended to system instructions."""

    def _turn(self, request: "Request[Any, Any, Any]", data: "ChatRequest") -> "TurnRequest":
        """Build TurnRequest from connection request and payload data."""
        return TurnRequest(
            user_message=data.message,
            session_id=data.session_id,
            dynamic_context=data.dynamic_context if self.allow_client_dynamic_context else None,
            context=ToolContext.from_connection(request),
        )

    @post("/chat", middleware=[StreamCleanupMiddleware()], status_code=HTTP_200_OK)
    async def chat(
        self,
        request: "Request[Any, Any, Any]",
        data: "JSONBody[ChatRequest]",
        runtime: "NamedDependency[AgentRuntime]",
    ) -> "ServerSentEvent":
        """Stream an agent turn over Server-Sent Events from a typed chat payload."""
        turn_req = self._turn(request, data)
        encoders = resolve_handler_type_encoders(request.route_handler)

        async def _producer(send: "MemoryObjectSendStream[AgentStreamFrame]") -> None:
            await runtime.produce(turn_req, send)

        owner: StreamOwner[AgentStreamFrame, None] = start_stream(
            request.scope,
            _producer,
            capacity=runtime.stream_buffer,
            cleanup_timeout=DEFAULT_STREAM_CLEANUP_TIMEOUT,
        )
        try:
            first = await prefetch_stream(request.scope, request.receive, owner)
        except anyio.EndOfStream:
            first = None

        turn_id = first.turn_id if first is not None else uuid4().hex

        async def events() -> "AsyncIterator[ServerSentEventMessage]":
            terminal_yielded = False
            last_seq = 0
            try:
                if first is not None:
                    if first.event_type in TERMINAL_EVENTS:
                        terminal_yielded = True
                    last_seq = max(last_seq, first.seq)
                    yield first.to_sse_message(encoders)
                while True:
                    frame: AgentStreamFrame | None = None
                    with anyio.move_on_after(self.ping_interval) as idle:
                        try:
                            frame = await owner.receiver.receive()
                        except anyio.EndOfStream:
                            break
                    if idle.cancelled_caught or frame is None:
                        yield AgentStreamFrame(event_type="ping", turn_id=turn_id).to_sse_message(encoders)
                        continue
                    if frame.event_type in TERMINAL_EVENTS:
                        terminal_yielded = True
                    last_seq = max(last_seq, frame.seq)
                    yield frame.to_sse_message(encoders)
                try:
                    await owner.result()
                except BudgetExceededError as exc:
                    if not terminal_yielded:
                        err_frame = AgentStreamFrame(
                            event_type="error",
                            turn_id=turn_id,
                            seq=last_seq + 1,
                            payload={"error": str(exc)},
                        )
                        yield err_frame.to_sse_message(encoders)
                except Exception:  # noqa: BLE001
                    if not terminal_yielded:
                        err_frame = AgentStreamFrame(
                            event_type="error",
                            turn_id=turn_id,
                            seq=last_seq + 1,
                            payload={"error": "Internal agent error"},
                        )
                        yield err_frame.to_sse_message(encoders)
            finally:
                await owner.close()

        return ServerSentEvent(events())

    @post("/turns", status_code=HTTP_200_OK)
    async def create_turn(
        self,
        request: "Request[Any, Any, Any]",
        data: "JSONBody[ChatRequest]",
        runtime: "NamedDependency[AgentRuntime]",
    ) -> "TurnResult":
        """Execute an agent turn synchronously returning final TurnResult."""
        turn_req = self._turn(request, data)
        try:
            res = await runtime.run_turn(turn_req)
        except BudgetExceededError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        return TurnResult(
            session_id=res.session_id,
            turn_id=res.turn_id,
            agent_name=res.agent_name,
            output=res.output,
            messages=res.messages,
            token_usage=res.token_usage,
        )

    @get("/sessions/{session_id:str}")
    async def get_session(
        self,
        request: "Request[Any, Any, Any]",
        session_id: "FromPath[str]",
        runtime: "NamedDependency[AgentRuntime]",
    ) -> "SessionHistory":
        """Return conversation history for a session scoped to caller identity."""
        tool_ctx = ToolContext.from_connection(request)
        messages = await runtime.get_history(tool_ctx, session_id)
        if messages is None:
            raise SessionNotFoundError(session_id)
        return SessionHistory(
            session_id=session_id,
            messages=messages,
        )

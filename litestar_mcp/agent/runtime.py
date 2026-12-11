"""Guarded agent runtime managing multi-turn tool calling, delegation, and telemetry."""

import inspect
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from uuid import uuid4

import anyio
import msgspec
from litestar.di import Provide
from litestar.plugins import InitPluginProtocol

from litestar_mcp.agent.guards import BudgetExceededError, TurnBudget
from litestar_mcp.agent.models import GoogleGenAIClient, ModelClient, ModelDelta
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER, MemorySessionStore, SessionStore
from litestar_mcp.agent.spec import TRANSFER_TOOL_NAME, Agent, AgentGroup, AgentMessage, ProviderReplay
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT
from litestar_mcp.core.observability import SpanManager
from litestar_mcp.core.tools import Tool, ToolCall, ToolResult, execute_tool_calls

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from litestar.config.app import AppConfig

    from litestar_mcp.core.context import ToolContext

CompactionHook = Callable[[list[AgentMessage]], Awaitable[list[AgentMessage]] | list[AgentMessage]]
ToolApprovalDecision = Literal["approve", "reject", "cancel"]
ToolApprovalHandler = Callable[[Tool, ToolCall], Awaitable[ToolApprovalDecision]]

__all__ = (
    "AgentRuntime",
    "CompactionHook",
    "ToolApprovalDecision",
    "ToolApprovalHandler",
    "TurnCancelledError",
    "TurnRequest",
    "TurnResponse",
)


class TurnCancelledError(Exception):
    """Raised when an agent turn is cancelled via TurnRequest.cancel_event or an approval handler."""


_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TurnRequest:
    """Input parameters for one agent turn execution."""

    user_message: "str" = ""
    """User prompt text initiating the agent turn."""
    session_id: "str | None" = None
    """Optional session identifier to resume an existing conversation."""
    turn_id: "str | None" = None
    """Optional caller-supplied identifier for the turn."""
    dynamic_context: "dict[str, Any] | str | None" = None
    """Optional per-turn context prepended to the active agent's instructions."""
    context: "ToolContext | None" = None
    """Request-scoped tool execution and principal ownership context."""
    extra_tools: "tuple[Tool, ...]" = ()
    """Per-turn dynamic tools merged into the active tool map without mutating Agent.tools."""
    agent_name: "str | None" = None
    """Optional starting specialist or coordinator agent name when targeting an AgentGroup."""
    approval_handler: "ToolApprovalHandler | None" = None
    """Optional async callback invoked before each tool call to approve, reject, or cancel execution."""
    cancel_event: "anyio.Event | None" = None
    """Optional cooperative cancellation signal checked during streaming and tool execution."""


@dataclass(slots=True)
class TurnResponse:
    """Aggregated result of a completed agent turn."""

    session_id: "str"
    """Session identifier under which the turn history was persisted."""
    turn_id: "str"
    """Unique identifier for the completed turn."""
    output: "str"
    """Concatenated assistant text output produced across the turn."""
    agent_name: "str"
    """Name of the active agent at the end of the turn."""
    messages: "list[AgentMessage]" = field(default_factory=list)
    """Full conversation history including the newly appended turn messages."""
    token_usage: "dict[str, int]" = field(default_factory=dict)
    """Aggregated token usage counts for prompt, completion, and thought tokens."""

    @property
    def content(self) -> "str":
        """Alias for output text produced by the turn."""
        return self.output


async def _next_before(
    iterator: "AsyncIterator[ModelDelta]",
    deadline: "float",
) -> "ModelDelta | None":
    """Await one model delta under the turn deadline without spanning a yield."""
    with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
        return await anext(iterator, None)


_T = TypeVar("_T")


async def _await_or_cancel(
    factory: "Callable[[], Awaitable[_T]]",
    cancel_event: "anyio.Event | None",
    message: "str",
) -> "_T":
    """Run ``factory()`` while aborting promptly with ``TurnCancelledError`` if ``cancel_event`` fires.

    Captures non-cancellation exceptions raised inside the task group body so
    AnyIO does not wrap ``TimeoutError`` or model/tool exceptions in an
    ``ExceptionGroup``.
    """
    if cancel_event is None:
        return await factory()
    if cancel_event.is_set():
        raise TurnCancelledError(message)

    work_scope = anyio.CancelScope()
    cancelled = False
    body_error: BaseException | None = None
    result: Any = None
    has_result = False

    async def _watch_cancel() -> None:
        nonlocal cancelled
        await cancel_event.wait()
        cancelled = True
        work_scope.cancel()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_watch_cancel)
            try:
                with work_scope:
                    result = await factory()
                    has_result = True
            except BaseException as exc:
                body_error = exc
                raise
            finally:
                tg.cancel_scope.cancel()
    except BaseException:
        if cancelled:
            raise TurnCancelledError(message) from None
        if body_error is not None:
            raise body_error from None
        raise

    if cancelled or not has_result:
        raise TurnCancelledError(message)
    return cast("_T", result)


def _process_delta(
    delta: "ModelDelta",
    active_agent: "Agent",
    turn_id: "str",
    turn_text: "list[str]",
    tool_calls: "list[ToolCall]",
    token_usage: "dict[str, int]",
) -> "AgentStreamFrame | None":
    """Process an incremental model delta and update turn state."""
    if delta.event_type == "delta" and delta.text:
        turn_text.append(delta.text)
        return AgentStreamFrame(
            turn_id=turn_id,
            event_type="delta",
            text=delta.text,
            agent_name=active_agent.name,
        )
    if delta.event_type == "thought" and delta.text:
        return AgentStreamFrame(
            turn_id=turn_id,
            event_type="thought",
            text=delta.text,
            agent_name=active_agent.name,
        )
    if delta.event_type == "tool_call" and delta.tool_name:
        call = ToolCall(
            name=delta.tool_name,
            call_id=delta.call_id or "",
            arguments=delta.arguments or {},
            provider_metadata=delta.provider_metadata or {},
        )
        tool_calls.append(call)
        return AgentStreamFrame(
            turn_id=turn_id,
            event_type="tool_call",
            tool_name=delta.tool_name,
            call_id=delta.call_id,
            agent_name=active_agent.name,
            payload=delta.arguments or {},
        )
    if delta.event_type == "usage":
        if delta.prompt_tokens is not None:
            token_usage["prompt_tokens"] = token_usage.get("prompt_tokens", 0) + delta.prompt_tokens
        if delta.completion_tokens is not None:
            token_usage["completion_tokens"] = token_usage.get("completion_tokens", 0) + delta.completion_tokens
        if delta.thought_tokens is not None:
            token_usage["thought_tokens"] = token_usage.get("thought_tokens", 0) + delta.thought_tokens
        if delta.cached_input_tokens is not None:
            token_usage["cached_input_tokens"] = token_usage.get("cached_input_tokens", 0) + delta.cached_input_tokens
        if delta.cache_write_input_tokens is not None:
            token_usage["cache_write_input_tokens"] = (
                token_usage.get("cache_write_input_tokens", 0) + delta.cache_write_input_tokens
            )
    return None


def _check_agent_transfer(
    target: "Agent | AgentGroup",
    active_agent: "Agent",
    tool_calls: "list[ToolCall]",
    tool_results: "list[ToolResult]",
    turn_id: "str",
) -> "tuple[Agent | None, AgentStreamFrame | None]":
    """Check if any successful coordinator tool call triggered an agent transfer."""
    if not isinstance(target, AgentGroup) or active_agent is not target.coordinator:
        return None, None
    for call, result in zip(tool_calls, tool_results, strict=False):
        if result.is_error:
            continue
        new_agent = target.resolve_transfer(call)
        if new_agent is not None:
            frame = AgentStreamFrame(
                turn_id=turn_id,
                event_type="agent_transfer",
                agent_name=new_agent.name,
                payload={"reason": call.arguments.get("reason", "")},
            )
            return new_agent, frame
    return None, None


class AgentRuntime(InitPluginProtocol):
    """Runs agent turns with budgets, owner-scoped sessions, and streamed frames.

    Register the runtime in `Litestar(plugins=[...])` to provide it as the
    `runtime` dependency used by `AgentChatController`.
    """

    target: "Agent | AgentGroup"
    """Root `Agent` or `AgentGroup` orchestrated by this runtime."""
    default_model: "ModelClient | None"
    """Optional fallback `ModelClient` used when an agent does not specify its own model."""
    budget: TurnBudget
    """`TurnBudget` enforcing maximum turns, tool calls, and wall-clock timeout per turn."""
    sessions: SessionStore
    """`SessionStore` backend persisting owner-scoped conversation histories."""
    span_manager: SpanManager
    """OpenTelemetry `SpanManager` recording `invoke_agent` and `execute_tool` spans."""
    compaction_hook: "CompactionHook | None"
    """Optional callback invoked before each model call to compact conversation history."""
    stream_buffer: int
    """In-memory channel buffer capacity for streamed `AgentStreamFrame` items."""

    def __init__(
        self,
        target: "Agent | AgentGroup",
        *,
        default_model: "ModelClient | None" = None,
        budget: "TurnBudget | None" = None,
        sessions: "SessionStore | None" = None,
        span_manager: "SpanManager | None" = None,
        compaction_hook: "CompactionHook | None" = None,
        stream_buffer: "int" = 64,
    ) -> "None":
        """Initialize runtime with target agent or group and execution policies."""
        self.target = target
        self.default_model = default_model
        self.budget = budget or TurnBudget()
        self.sessions = sessions or MemorySessionStore()
        self.span_manager = span_manager or SpanManager()
        self.compaction_hook = compaction_hook
        self.stream_buffer = stream_buffer
        self._model_cache: dict[str, ModelClient] = {}

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Provide this runtime as the application's ``runtime`` dependency.

        Returns:
            The updated application configuration.
        """
        app_config.dependencies.setdefault("runtime", Provide(self._provide_runtime, sync_to_thread=False))
        app_config.signature_namespace.setdefault("AgentRuntime", AgentRuntime)
        return app_config

    def _provide_runtime(self) -> "AgentRuntime":
        """Return this runtime for the ``runtime`` dependency."""
        return self

    def _resolve_model(self, agent: "Agent") -> "ModelClient":
        """Resolve active model client for an agent."""
        if isinstance(agent.model, ModelClient):
            return agent.model
        if isinstance(agent.model, str):
            client = self._model_cache.get(agent.model)
            if client is None:
                client = GoogleGenAIClient(model=agent.model)
                self._model_cache[agent.model] = client
            return client
        if self.default_model is not None:
            return self.default_model
        default_client = self._model_cache.get("")
        if default_client is None:
            default_client = GoogleGenAIClient()
            self._model_cache[""] = default_client
        return default_client

    async def _resolve_session(self, turn: "TurnRequest") -> "tuple[str, str, str]":
        """Resolve store owner, session id, and turn id."""
        owner = turn.context.owner_key() if turn.context is not None else None
        if owner is not None:
            store_owner = owner
            sid = turn.session_id or uuid4().hex
        else:
            store_owner = ANONYMOUS_OWNER
            if turn.session_id:
                existing = await self.sessions.load(ANONYMOUS_OWNER, turn.session_id)
                sid = turn.session_id if existing is not None else uuid4().hex
            else:
                sid = uuid4().hex
        tid = turn.turn_id or uuid4().hex
        return store_owner, sid, tid

    async def get_history(
        self,
        context: "ToolContext | None",
        session_id: "str",
    ) -> "list[AgentMessage] | None":
        """Return conversation history scoped to connection owner."""
        owner = context.owner_key() if context is not None else None
        store_owner = owner if owner is not None else ANONYMOUS_OWNER
        return await self.sessions.load(store_owner, session_id)

    async def _apply_compaction(self, messages: "list[AgentMessage]") -> "list[AgentMessage]":
        """Run history compaction hook if configured."""
        if self.compaction_hook is None:
            return messages
        result = self.compaction_hook(messages)
        if inspect.isawaitable(result):
            return await result
        return result

    def _resolve_starting_agent(self, agent_name: "str | None") -> "Agent":
        """Resolve the starting active agent for a turn, validating any explicit agent_name."""
        if isinstance(self.target, AgentGroup):
            if agent_name is not None:
                return self.target.get_agent(agent_name)
            return self.target.coordinator
        if agent_name is not None and agent_name != self.target.name:
            msg = f"Agent '{agent_name}' not found"
            raise KeyError(msg)
        return self.target

    async def _execute_tools(
        self,
        calls: "list[ToolCall]",
        tools_map: "dict[str, Tool]",
        context: "Any",
        turn_id: "str",
        active_agent: "Agent",
        *,
        approval_handler: "ToolApprovalHandler | None" = None,
        cancel_event: "anyio.Event | None" = None,
    ) -> "tuple[list[ToolResult], list[AgentStreamFrame]]":
        """Execute tool calls in parallel with optional approval gating and build stream frames.

        The caller checks ``cancel_event`` before calling, and every await in
        here is followed by its own check, so cancellation is observed at each
        point where the event can change.
        """
        results_by_index: dict[int, ToolResult] = {}
        executable_indices: list[int] = []
        executable_calls: list[ToolCall] = []

        if approval_handler is not None:
            for idx, call in enumerate(calls):
                if cancel_event is not None and cancel_event.is_set():
                    msg = "Turn cancelled before tool approval"
                    raise TurnCancelledError(msg)
                tool_obj = tools_map.get(call.name)
                if tool_obj is None:
                    executable_indices.append(idx)
                    executable_calls.append(call)
                    continue
                decision: str = await _await_or_cancel(
                    partial(approval_handler, tool_obj, call),
                    cancel_event,
                    "Turn cancelled during tool approval",
                )
                if cancel_event is not None and cancel_event.is_set():
                    msg = "Turn cancelled during tool approval"
                    raise TurnCancelledError(msg)
                if decision == "approve":
                    executable_indices.append(idx)
                    executable_calls.append(call)
                elif decision == "reject":
                    results_by_index[idx] = ToolResult(
                        call_id=call.call_id,
                        name=call.name,
                        content={"error": "Tool execution rejected by approval handler"},
                        is_error=True,
                    )
                elif decision == "cancel":
                    msg = "Tool execution cancelled by approval handler"
                    raise TurnCancelledError(msg)
                else:
                    msg = f"Invalid approval decision: {decision!r}"
                    raise ValueError(msg)
        else:
            executable_indices = list(range(len(calls)))
            executable_calls = calls

        if executable_calls:
            tool_spans = [
                self.span_manager.start_tool_span(
                    tool_name=call.name,
                    call_id=call.call_id,
                )
                for call in executable_calls
            ]
            try:
                executed_results = await _await_or_cancel(
                    lambda: execute_tool_calls(
                        executable_calls,
                        tools_map,
                        context=context,
                    ),
                    cancel_event,
                    "Turn cancelled during tool execution",
                )
            finally:
                for s in tool_spans:
                    self.span_manager.end_span(s)
            if cancel_event is not None and cancel_event.is_set():
                msg = "Turn cancelled during tool execution"
                raise TurnCancelledError(msg)
            results_by_index.update(zip(executable_indices, executed_results, strict=True))

        raw_results = [results_by_index[idx] for idx in range(len(calls))]
        frames = [
            AgentStreamFrame(
                turn_id=turn_id,
                event_type="tool_result",
                tool_name=res.name,
                call_id=res.call_id,
                agent_name=active_agent.name,
                payload={
                    "call_id": res.call_id,
                    "name": res.name,
                    "content": res.content,
                    "is_error": res.is_error,
                },
            )
            for res in raw_results
        ]
        return raw_results, frames

    async def produce(
        self,
        turn: "TurnRequest",
        send: "MemoryObjectSendStream[AgentStreamFrame] | None" = None,
    ) -> "TurnResponse":
        """Execute turn loop as a producer coroutine emitting frames to ``send`` when provided.

        When ``send`` is ``None`` (as in ``run_turn``), frames are discarded without
        buffering in memory. Session lock acquisition and compaction hooks run under
        the turn deadline while consumer backpressure remains outside it. Unexpected
        errors are logged and reported to stream consumers as a generic message.
        """
        store_owner, sid, tid = await self._resolve_session(turn)
        seq_counter = 0

        async def emit(frame: "AgentStreamFrame") -> "None":
            if send is None:
                return
            nonlocal seq_counter
            seq_counter += 1
            stamped = msgspec.structs.replace(frame, seq=seq_counter)
            await send.send(stamped)

        active_agent = self._resolve_starting_agent_or_emit(turn.agent_name, send, tid, seq_counter + 1)
        self._validate_extra_tools(turn.extra_tools)
        group_name = self.target.coordinator.name if isinstance(self.target, AgentGroup) else None

        span = self.span_manager.start_agent_span(
            agent_name=active_agent.name,
            agent_group=group_name,
            session_id=sid,
            turn_id=tid,
        )
        span_ended = False

        try:
            with self.span_manager.use(span):
                await emit(
                    AgentStreamFrame(
                        event_type="session",
                        turn_id=tid,
                        agent_name=active_agent.name,
                        payload={"session_id": sid, "turn_id": tid},
                    )
                )

                deadline = anyio.current_time() + self.budget.timeout_seconds
                active_agent, messages, output_text, token_usage = await self._run_locked_turn(
                    store_owner=store_owner,
                    sid=sid,
                    tid=tid,
                    turn=turn,
                    active_agent=active_agent,
                    deadline=deadline,
                    emit=emit,
                )

                await emit(
                    AgentStreamFrame(
                        event_type="complete",
                        turn_id=tid,
                        agent_name=active_agent.name,
                        payload={
                            "output": output_text,
                            "token_usage": token_usage,
                        },
                    )
                )

                self.span_manager.set_usage(
                    span,
                    token_usage.get("prompt_tokens", 0),
                    token_usage.get("completion_tokens", 0),
                )
                self.span_manager.end_span(span)
                span_ended = True
                return TurnResponse(
                    session_id=sid,
                    turn_id=tid,
                    output=output_text,
                    agent_name=active_agent.name,
                    messages=messages,
                    token_usage=token_usage,
                )
        except TimeoutError as exc:
            budget_err = BudgetExceededError(f"Turn timed out after {self.budget.timeout_seconds}s")
            self.span_manager.end_span(span, error=budget_err)
            span_ended = True
            self._send_error_frame(send, tid, seq_counter + 1, active_agent.name, str(budget_err))
            raise budget_err from exc
        except BudgetExceededError as exc:
            self.span_manager.end_span(span, error=exc)
            span_ended = True
            self._send_error_frame(send, tid, seq_counter + 1, active_agent.name, str(exc))
            raise
        except TurnCancelledError:
            self.span_manager.end_span(span)
            span_ended = True
            raise
        except Exception as exc:
            _logger.exception("Unhandled error in agent runtime turn %s", tid)
            self.span_manager.end_span(span, error=exc)
            span_ended = True
            self._send_error_frame(send, tid, seq_counter + 1, active_agent.name, "Internal agent error")
            raise
        finally:
            if not span_ended:
                self.span_manager.end_span(span)

    async def _run_locked_turn(
        self,
        *,
        store_owner: "str",
        sid: "str",
        tid: "str",
        turn: "TurnRequest",
        active_agent: "Agent",
        deadline: "float",
        emit: "Callable[[AgentStreamFrame], Awaitable[None]]",
    ) -> "tuple[Agent, list[AgentMessage], str, dict[str, int]]":
        """Acquire the per-session lock under ``deadline``, run the turn loop, and save history."""
        if turn.cancel_event is not None and turn.cancel_event.is_set():
            msg = "Turn cancelled before start"
            raise TurnCancelledError(msg)
        lock_cm = self.sessions.lock(store_owner, sid)
        with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
            await lock_cm.__aenter__()
        lock_exc: tuple[Any, Any, Any] = (None, None, None)
        try:
            history = await self.sessions.load(store_owner, sid)
            messages: list[AgentMessage] = list(history) if history is not None else []
            if turn.user_message:
                messages.append(AgentMessage(role="user", content=turn.user_message))
            token_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
            accumulated_text: list[str] = []
            final_agent = await self._execute_turn_loop(
                active_agent=active_agent,
                messages=messages,
                turn=turn,
                tid=tid,
                deadline=deadline,
                emit=emit,
                accumulated_text=accumulated_text,
                token_usage=token_usage,
            )
            await self.sessions.save(store_owner, sid, messages)
            return final_agent, messages, "".join(accumulated_text), token_usage
        except BaseException:
            lock_exc = sys.exc_info()
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await lock_cm.__aexit__(*lock_exc)

    def _resolve_starting_agent_or_emit(
        self,
        agent_name: "str | None",
        send: "MemoryObjectSendStream[AgentStreamFrame] | None",
        turn_id: "str",
        seq: "int",
    ) -> "Agent":
        """Resolve the turn's starting agent, emitting a terminal error frame on lookup failure."""
        try:
            return self._resolve_starting_agent(agent_name)
        except KeyError as exc:
            fallback_name = self.target.coordinator.name if isinstance(self.target, AgentGroup) else self.target.name
            self._send_error_frame(send, turn_id, seq, fallback_name, str(exc))
            raise

    @staticmethod
    def _send_error_frame(
        send: "MemoryObjectSendStream[AgentStreamFrame] | None",
        turn_id: "str",
        seq: "int",
        agent_name: "str",
        message: "str",
    ) -> "None":
        """Best-effort non-blocking send of a terminal error frame when streaming."""
        if send is None:
            return
        err_frame = AgentStreamFrame(
            event_type="error",
            turn_id=turn_id,
            seq=seq,
            agent_name=agent_name,
            payload={"error": message},
        )
        with suppress(anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
            send.send_nowait(err_frame)

    @asynccontextmanager
    async def open_stream(
        self,
        turn: "TurnRequest",
    ) -> "AsyncIterator[MemoryObjectReceiveStream[AgentStreamFrame]]":
        """Open a background task group streaming frames to an in-memory receive stream."""
        self._resolve_starting_agent(turn.agent_name)
        self._validate_extra_tools(turn.extra_tools)
        send, receive = anyio.create_memory_object_stream[AgentStreamFrame](self.stream_buffer)
        async with anyio.create_task_group() as tg:

            async def _runner() -> None:
                async with send:
                    try:
                        await self.produce(turn, send)
                    except Exception:
                        _logger.debug("Exception in stream producer", exc_info=True)

            tg.start_soon(_runner)
            try:
                async with receive:
                    yield receive
            finally:
                tg.cancel_scope.cancel()

    async def stream(
        self,
        turn: "TurnRequest",
    ) -> "AsyncIterator[AgentStreamFrame]":
        """Yield stream frames sequentially from open_stream."""
        async with self.open_stream(turn) as stream_ctx:
            async for frame in stream_ctx:
                yield frame

    async def run_turn(self, turn: "TurnRequest") -> "TurnResponse":
        """Run turn to completion without buffering stream frames and return TurnResponse."""
        return await self.produce(turn, None)

    def _validate_extra_tools(self, extra_tools: "tuple[Tool, ...]") -> "None":
        """Validate `extra_tools` up front against every agent tool set and the reserved transfer name."""
        if not extra_tools:
            return
        agents = (
            [self.target.coordinator, *self.target.specialists.values()]
            if isinstance(self.target, AgentGroup)
            else [self.target]
        )
        existing_names: set[str] = set()
        for agent in agents:
            active_tools = self.target.tools_for(agent) if isinstance(self.target, AgentGroup) else agent.tool_set
            existing_names.update(tool.name for tool in active_tools)
        seen_extra: set[str] = set()
        for extra in extra_tools:
            if extra.name == TRANSFER_TOOL_NAME:
                msg = f"Extra tool name {TRANSFER_TOOL_NAME!r} is reserved for agent transfer"
                raise ValueError(msg)
            if extra.name in existing_names or extra.name in seen_extra:
                msg = f"Extra tool name {extra.name!r} collides with an existing tool"
                raise ValueError(msg)
            seen_extra.add(extra.name)

    def _build_tools_map(self, active_agent: "Agent", extra_tools: "tuple[Tool, ...]") -> "dict[str, Tool]":
        """Build the per-turn tool map, merging validated `extra_tools` without mutating the agent."""
        active_tools = (
            self.target.tools_for(active_agent) if isinstance(self.target, AgentGroup) else active_agent.tool_set
        )
        tools_map: dict[str, Tool] = {t.name: t for t in active_tools}
        for extra in extra_tools:
            tools_map[extra.name] = extra
        return tools_map

    async def _execute_turn_loop(
        self,
        active_agent: Agent,
        messages: list[AgentMessage],
        turn: "TurnRequest",
        tid: str,
        deadline: float,
        emit: Callable[[AgentStreamFrame], Awaitable[None]],
        accumulated_text: list[str],
        token_usage: dict[str, int],
    ) -> Agent:
        """Run the multi-turn model calling and tool execution loop."""
        completed_naturally = False
        total_tool_calls = 0

        for _ in range(self.budget.max_turns):
            if turn.cancel_event is not None and turn.cancel_event.is_set():
                msg = "Turn cancelled"
                raise TurnCancelledError(msg)
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
                messages[:] = await self._apply_compaction(messages)
            model_client = self._resolve_model(active_agent)
            tools_map = self._build_tools_map(active_agent, turn.extra_tools)
            instructions = active_agent.combined_instructions
            if turn.dynamic_context:
                instructions = f"{turn.dynamic_context}\n\n{instructions}"

            turn_text: list[str] = []
            tool_calls: list[ToolCall] = []

            stream_iter = model_client.stream_turn(
                system_instruction=instructions,
                messages=messages,
                tools=list(tools_map.values()),
            )
            turn_replay = await self._drain_stream(
                stream_iter,
                deadline,
                active_agent,
                tid,
                turn_text,
                tool_calls,
                token_usage,
                emit,
                total_tool_calls=total_tool_calls,
                max_tool_calls=self.budget.max_tool_calls,
                cancel_event=turn.cancel_event,
            )

            complete_turn_text = "".join(turn_text)
            if complete_turn_text:
                accumulated_text.append(complete_turn_text)

            if not tool_calls:
                messages.append(
                    AgentMessage(
                        role="assistant",
                        content=complete_turn_text,
                        agent_name=active_agent.name,
                        provider_replay=turn_replay,
                    )
                )
                completed_naturally = True
                break

            total_tool_calls += len(tool_calls)
            if total_tool_calls > self.budget.max_tool_calls:
                msg = (
                    f"Tool call budget exceeded "
                    f"({total_tool_calls} > {self.budget.max_tool_calls}, "
                    f"max_tool_calls={self.budget.max_tool_calls})"
                )
                raise BudgetExceededError(msg)

            messages.append(
                AgentMessage(
                    role="assistant",
                    content=complete_turn_text,
                    tool_calls=tool_calls,
                    agent_name=active_agent.name,
                    provider_replay=turn_replay,
                )
            )

            if turn.cancel_event is not None and turn.cancel_event.is_set():
                msg = "Turn cancelled before tool execution"
                raise TurnCancelledError(msg)
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
                tool_results, result_frames = await self._execute_tools(
                    tool_calls,
                    tools_map,
                    turn.context,
                    tid,
                    active_agent,
                    approval_handler=turn.approval_handler,
                    cancel_event=turn.cancel_event,
                )
            for f in result_frames:
                await emit(f)

            messages.append(
                AgentMessage(
                    role="tool",
                    content="",
                    tool_results=tool_results,
                    agent_name=active_agent.name,
                )
            )

            new_agent, transfer_frame = _check_agent_transfer(self.target, active_agent, tool_calls, tool_results, tid)
            if new_agent is not None:
                active_agent = new_agent
            if transfer_frame is not None:
                await emit(transfer_frame)

        if not completed_naturally:
            msg = f"Turn budget exceeded (max_turns={self.budget.max_turns})"
            raise BudgetExceededError(msg)

        return active_agent

    @staticmethod
    async def _drain_stream(
        stream_iter: AsyncIterator[ModelDelta],
        deadline: float,
        active_agent: Agent,
        tid: str,
        turn_text: list[str],
        tool_calls: list[ToolCall],
        token_usage: dict[str, int],
        emit: Callable[[AgentStreamFrame], Awaitable[None]],
        *,
        total_tool_calls: int,
        max_tool_calls: int,
        cancel_event: "anyio.Event | None" = None,
    ) -> "ProviderReplay | None":
        """Drain model delta stream until completion, deadline, or cancellation with bounded cleanup."""

        async def _drain_loop() -> "ProviderReplay | None":
            turn_replay: ProviderReplay | None = None
            while True:
                delta = await _next_before(stream_iter, deadline)
                if delta is None:
                    break
                if delta.event_type == "usage" and delta.provider_replay is not None:
                    turn_replay = delta.provider_replay
                frame = _process_delta(delta, active_agent, tid, turn_text, tool_calls, token_usage)
                if frame is not None and not (
                    frame.event_type == "tool_call" and total_tool_calls + len(tool_calls) > max_tool_calls
                ):
                    await emit(frame)
            return turn_replay

        try:
            return await _await_or_cancel(
                _drain_loop,
                cancel_event,
                "Turn cancelled during model stream",
            )
        finally:
            if hasattr(stream_iter, "aclose"):
                aclose_fn = cast("Any", stream_iter).aclose
                with anyio.CancelScope(shield=True), anyio.move_on_after(DEFAULT_STREAM_CLEANUP_TIMEOUT):
                    res = aclose_fn()
                    if inspect.isawaitable(res):
                        await res

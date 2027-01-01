"""Guarded agent runtime managing multi-turn tool calling, delegation, and telemetry."""

import inspect
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, cast, runtime_checkable
from uuid import uuid4

import anyio
import msgspec
from litestar.plugins import InitPlugin

from litestar_mcp._compat import register_provider
from litestar_mcp.agent.guards import BudgetExceededError, TurnBudget
from litestar_mcp.agent.models import (
    GenerationOptions,
    GoogleGenAIClient,
    ModelClient,
    ModelDelta,
    stream_turn_with_options,
)
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER, MemorySessionStore, SessionStore
from litestar_mcp.agent.spec import (
    FINISH_TASK_TOOL_NAME,
    TRANSFER_TOOL_NAME,
    Agent,
    AgentGroup,
    AgentMessage,
    ProviderReplay,
)
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT
from litestar_mcp.core.observability import SpanManager
from litestar_mcp.core.serialization import encode_json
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
    "HookContext",
    "HookSuppress",
    "ModelHookRequest",
    "RuntimeHook",
    "ToolApprovalDecision",
    "ToolApprovalHandler",
    "TurnCancelledError",
    "TurnRequest",
    "TurnResponse",
)


class TurnCancelledError(Exception):
    """Raised when an agent turn is cancelled via TurnRequest.cancel_event or an approval handler."""


class HookSuppress:
    """Sentinel returned by `RuntimeHook.on_event` to suppress emission of a stream frame."""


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
    hooks: "tuple[RuntimeHook, ...]" = ()
    """Per-turn lifecycle hooks invoked after runtime-level hooks."""
    generation_options: "GenerationOptions | None" = None
    """Optional per-turn generation options overriding `Agent.generation_options`."""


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


@dataclass(slots=True)
class HookContext:
    """Mutable per-turn execution context passed to `RuntimeHook` callbacks."""

    session_id: "str"
    """Resolved session identifier for the active turn."""
    turn_id: "str"
    """Resolved turn identifier for the active turn."""
    owner: "str"
    """Session store owner key scoping conversation persistence."""
    agent: "Agent"
    """Currently active `Agent` executing the turn step."""
    turn: "TurnRequest"
    """Originating `TurnRequest` for the turn."""
    messages: "list[AgentMessage]"
    """Live conversation history list persisted at turn completion."""
    state: "dict[str, Any]" = field(default_factory=dict)
    """Scratch dictionary shared across hooks within a single turn."""
    token_usage: "dict[str, int]" = field(default_factory=dict)
    """Aggregated token usage counts updated during model streaming."""
    deadline: float = float("inf")
    """Monotonic time when the turn budget expires."""


@dataclass(slots=True)
class ModelHookRequest:
    """Mutable model invocation payload passed through `RuntimeHook.before_model`."""

    system_instruction: "str | None"
    """System instruction string sent to the model client."""
    messages: "list[AgentMessage]"
    """Transient message list sent to the model client for the current step."""
    tools: "list[Tool]"
    """Resolved tool definitions exposed to the model for the current step."""
    options: "GenerationOptions | None" = None
    """Effective generation options passed to `stream_turn_with_options`."""


@runtime_checkable
class RuntimeHook(Protocol):
    """Composable lifecycle hook interface invoked by `AgentRuntime`."""

    def before_run(self, ctx: "HookContext") -> "Awaitable[None] | None":
        """Run once after session history loads and before the turn loop starts."""
        return None

    def before_model(
        self,
        ctx: "HookContext",
        request: "ModelHookRequest",
    ) -> "Awaitable[ModelHookRequest | None] | ModelHookRequest | None":
        """Inspect or replace the `ModelHookRequest` before invoking the model client."""
        return None

    def after_model(
        self,
        ctx: "HookContext",
        messages: "list[AgentMessage]",
        tool_calls: "list[ToolCall]",
        text: "str",
    ) -> "Awaitable[str | None] | str | None":
        """Inspect model output or return replacement assistant text for the step."""
        return None

    def on_model_error(
        self,
        ctx: "HookContext",
        error: "BaseException",
    ) -> "Awaitable[BaseException | None] | BaseException | None":
        """Inspect or transform an exception raised during model streaming."""
        return None

    def before_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        tool: "Tool | None",
    ) -> "Awaitable[ToolCall | ToolResult | None] | ToolCall | ToolResult | None":
        """Inspect, rewrite, or short-circuit a tool call before execution."""
        return None

    def after_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        result: "ToolResult",
    ) -> "Awaitable[ToolResult | None] | ToolResult | None":
        """Inspect or replace a tool execution result before emission and persistence."""
        return None

    def on_tool_error(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        error: "BaseException",
    ) -> "Awaitable[ToolResult | None] | ToolResult | None":
        """Recover from an uncaught tool execution exception by returning a `ToolResult`."""
        return None

    def after_run(self, ctx: "HookContext", response: "TurnResponse") -> "Awaitable[None] | None":
        """Run once after the turn completes and the `TurnResponse` is assembled."""
        return None

    def on_event(
        self,
        ctx: "HookContext",
        frame: "AgentStreamFrame",
    ) -> "Awaitable[Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None] | Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None":
        """Inspect, transform, expand, or suppress a streamed `AgentStreamFrame`."""
        return None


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


async def _invoke_hook(hook: "RuntimeHook", method_name: "str", ctx: "HookContext", *args: "Any") -> "Any":
    """Invoke an optional synchronous or asynchronous hook method if present on `hook`."""
    fn = getattr(hook, method_name, None)
    if not callable(fn):
        return None
    result = fn(ctx, *args)
    if inspect.isawaitable(result):
        with anyio.fail_after(max(ctx.deadline - anyio.current_time(), 0.0)):
            return await result
    return result


def _resolve_generation_options(
    active_agent: "Agent",
    turn: "TurnRequest",
) -> "GenerationOptions | None":
    """Resolve effective generation options with turn overrides taking precedence over agent defaults."""
    return turn.generation_options if turn.generation_options is not None else active_agent.generation_options


def _validate_streaming_options(
    options: "GenerationOptions | None",
    *,
    is_streaming: "bool",
) -> "None":
    """Reject deferred service-tier options when streaming is active."""
    if is_streaming and options is not None and options.service_tier == "deferred" and options.stream is not False:
        msg = "service_tier='deferred' cannot be combined with streaming; use run_turn() or set stream=False"
        raise ValueError(msg)


def _seal_cancelled_tool_calls(
    tool_calls: "list[ToolCall]",
    partial_results: "dict[int, ToolResult]",
) -> "list[ToolResult]":
    """Build ordered tool results keeping completed entries and sealing unresolved calls."""
    sealed: list[ToolResult] = []
    seen_call_ids: set[str] = set()
    for idx, call in enumerate(tool_calls):
        existing = partial_results.get(idx)
        if existing is not None:
            if existing.call_id and existing.call_id in seen_call_ids:
                continue
            if existing.call_id:
                seen_call_ids.add(existing.call_id)
            sealed.append(existing)
            continue
        if call.call_id and call.call_id in seen_call_ids:
            continue
        if call.call_id:
            seen_call_ids.add(call.call_id)
        sealed.append(
            ToolResult(
                call_id=call.call_id,
                name=call.name,
                content={"error": "Tool call cancelled"},
                is_error=True,
            )
        )
    return sealed


def _extract_finish_task_output(
    tool_calls: "list[ToolCall]",
    tool_results: "list[ToolResult]",
) -> "str | None":
    """Return formatted output from a successful `finish_task` call, or None if unfinished."""
    for call, result in zip(tool_calls, tool_results, strict=False):
        if result.name != FINISH_TASK_TOOL_NAME or result.is_error:
            continue
        payload: Any = result.content if result.content is not None else call.arguments
        if isinstance(payload, str):
            return payload
        return encode_json(payload).decode("utf-8")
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


class AgentRuntime(InitPlugin):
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
    hooks: "tuple[RuntimeHook, ...]"
    """Runtime-level lifecycle hooks invoked on every turn."""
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
        hooks: "Sequence[RuntimeHook]" = (),
        stream_buffer: "int" = 64,
    ) -> "None":
        """Initialize runtime with target agent or group and execution policies."""
        self.target = target
        self.default_model = default_model
        self.budget = budget or TurnBudget()
        self.sessions = sessions or MemorySessionStore()
        self.span_manager = span_manager or SpanManager()
        self.compaction_hook = compaction_hook
        self.hooks = tuple(hooks)
        self.stream_buffer = stream_buffer
        self._model_cache: dict[str, ModelClient] = {}

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Provide this runtime as the application's ``runtime`` dependency.

        Returns:
            The updated application configuration.
        """
        register_provider(
            app_config,
            name="runtime",
            factory=self._provide_runtime,
            dep_type=AgentRuntime,
            sync_to_thread=False,
        )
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
                try:
                    with anyio.fail_after(self.budget.timeout_seconds):
                        existing = await self.sessions.load(ANONYMOUS_OWNER, turn.session_id)
                except TimeoutError as exc:
                    msg = f"Turn timed out after {self.budget.timeout_seconds}s"
                    raise BudgetExceededError(msg) from exc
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

    async def _prepare_tool_calls(
        self,
        calls: "list[ToolCall]",
        tools_map: "dict[str, Tool]",
        *,
        approval_handler: "ToolApprovalHandler | None",
        cancel_event: "anyio.Event | None",
        hook_ctx: "HookContext | None",
        hooks: "Sequence[RuntimeHook]",
        results_by_index: "dict[int, ToolResult]",
        effective_calls: "dict[int, ToolCall]",
    ) -> "tuple[list[int], list[ToolCall]]":
        """Run `before_tool` hooks and `approval_handler` gating, returning executable calls."""
        executable_indices: list[int] = []
        executable_calls: list[ToolCall] = []

        for idx, call in enumerate(calls):
            if cancel_event is not None and cancel_event.is_set():
                msg = "Turn cancelled before tool approval"
                raise TurnCancelledError(msg)

            current_call = call
            tool_obj = tools_map.get(current_call.name)
            short_circuit_result: ToolResult | None = None
            if hook_ctx is not None:
                for hook in hooks:
                    hook_res = await _invoke_hook(hook, "before_tool", hook_ctx, current_call, tool_obj)
                    if isinstance(hook_res, ToolResult):
                        short_circuit_result = hook_res
                        break
                    if isinstance(hook_res, ToolCall):
                        current_call = hook_res
                        tool_obj = tools_map.get(current_call.name)

            effective_calls[idx] = current_call
            if short_circuit_result is not None:
                results_by_index[idx] = short_circuit_result
                continue

            if approval_handler is None or tool_obj is None:
                executable_indices.append(idx)
                executable_calls.append(current_call)
                continue

            decision: str = await _await_or_cancel(
                partial(approval_handler, tool_obj, current_call),
                cancel_event,
                "Turn cancelled during tool approval",
            )
            if cancel_event is not None and cancel_event.is_set():
                msg = "Turn cancelled during tool approval"
                raise TurnCancelledError(msg)
            if decision == "approve":
                executable_indices.append(idx)
                executable_calls.append(current_call)
            elif decision == "reject":
                results_by_index[idx] = ToolResult(
                    call_id=current_call.call_id,
                    name=current_call.name,
                    content={"error": "Tool execution rejected by approval handler"},
                    is_error=True,
                )
            elif decision == "cancel":
                msg = "Tool execution cancelled by approval handler"
                raise TurnCancelledError(msg)
            else:
                msg = f"Invalid approval decision: {decision!r}"
                raise ValueError(msg)

        return executable_indices, executable_calls

    async def _run_executable_tools(
        self,
        executable_indices: "list[int]",
        executable_calls: "list[ToolCall]",
        tools_map: "dict[str, Tool]",
        context: "Any",
        *,
        cancel_event: "anyio.Event | None",
        hook_ctx: "HookContext | None",
        hooks: "Sequence[RuntimeHook]",
        results_by_index: "dict[int, ToolResult]",
    ) -> "None":
        """Execute approved tool calls concurrently and run `on_tool_error` on uncaught errors."""
        if not executable_calls:
            return

        tool_spans = [
            self.span_manager.start_tool_span(
                tool_name=call.name,
                call_id=call.call_id,
            )
            for call in executable_calls
        ]

        async def _run_one(idx: "int", call: "ToolCall") -> "None":
            try:
                executed = await execute_tool_calls([call], tools_map, context=context)
                results_by_index[idx] = executed[0]
            except TurnCancelledError:
                raise
            except Exception as exc:
                recovered: ToolResult | None = None
                if hook_ctx is not None:
                    for hook in hooks:
                        hook_res = await _invoke_hook(hook, "on_tool_error", hook_ctx, call, exc)
                        if isinstance(hook_res, ToolResult):
                            recovered = hook_res
                            break
                if recovered is not None:
                    results_by_index[idx] = recovered
                    return
                raise

        async def _run_batch() -> "None":
            if len(executable_calls) == 1:
                await _run_one(executable_indices[0], executable_calls[0])
                return
            async with anyio.create_task_group() as tg:
                for idx, call in zip(executable_indices, executable_calls, strict=True):
                    tg.start_soon(_run_one, idx, call)

        try:
            await _await_or_cancel(
                _run_batch,
                cancel_event,
                "Turn cancelled during tool execution",
            )
        finally:
            for s in tool_spans:
                self.span_manager.end_span(s)

        if cancel_event is not None and cancel_event.is_set():
            msg = "Turn cancelled during tool execution"
            raise TurnCancelledError(msg)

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
        hook_ctx: "HookContext | None" = None,
        hooks: "Sequence[RuntimeHook]" = (),
        partial_results: "dict[int, ToolResult] | None" = None,
    ) -> "tuple[list[ToolResult], list[AgentStreamFrame]]":
        """Execute tool calls in parallel with hook, approval, and error recovery gating."""
        results_by_index: dict[int, ToolResult] = partial_results if partial_results is not None else {}
        effective_calls: dict[int, ToolCall] = dict(enumerate(calls))

        executable_indices, executable_calls = await self._prepare_tool_calls(
            calls,
            tools_map,
            approval_handler=approval_handler,
            cancel_event=cancel_event,
            hook_ctx=hook_ctx,
            hooks=hooks,
            results_by_index=results_by_index,
            effective_calls=effective_calls,
        )

        await self._run_executable_tools(
            executable_indices,
            executable_calls,
            tools_map,
            context,
            cancel_event=cancel_event,
            hook_ctx=hook_ctx,
            hooks=hooks,
            results_by_index=results_by_index,
        )

        raw_results: list[ToolResult] = []
        for idx in range(len(calls)):
            current_result = results_by_index[idx]
            if hook_ctx is not None:
                call_for_hook = effective_calls[idx]
                for hook in hooks:
                    updated_result = await _invoke_hook(hook, "after_tool", hook_ctx, call_for_hook, current_result)
                    if isinstance(updated_result, ToolResult):
                        current_result = updated_result
            raw_results.append(current_result)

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

    @staticmethod
    async def _emit_through_hooks(
        send: "MemoryObjectSendStream[AgentStreamFrame]",
        hooks: "Sequence[RuntimeHook]",
        hook_ctx: "HookContext",
        frame: "AgentStreamFrame",
        seq_state: "list[int]",
        start_idx: "int" = 0,
    ) -> "None":
        """Filter, transform, or expand a stream frame through `on_event` hooks before sending."""
        current = frame
        for idx in range(start_idx, len(hooks)):
            result = await _invoke_hook(hooks[idx], "on_event", hook_ctx, current)
            if result is None:
                continue
            if result is HookSuppress or isinstance(result, HookSuppress):
                return
            if isinstance(result, AgentStreamFrame):
                current = result
                continue
            if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
                for item in result:
                    if isinstance(item, AgentStreamFrame):
                        await AgentRuntime._emit_through_hooks(
                            send,
                            hooks,
                            hook_ctx,
                            item,
                            seq_state,
                            idx + 1,
                        )
                return
        seq_state[0] += 1
        stamped = msgspec.structs.replace(current, seq=seq_state[0])
        await send.send(stamped)

    async def _finalize_produce(
        self,
        *,
        span: "Any",
        sid: "str",
        tid: "str",
        active_agent: "Agent",
        output_text: "str",
        messages: "list[AgentMessage]",
        token_usage: "dict[str, int]",
        emit: "Callable[[AgentStreamFrame], Awaitable[None]]",
        hooks: "Sequence[RuntimeHook]",
        hook_ctx: "HookContext",
    ) -> "TurnResponse":
        """Run completion hooks before reporting success to the consumer."""
        response = TurnResponse(
            session_id=sid,
            turn_id=tid,
            output=output_text,
            agent_name=active_agent.name,
            messages=messages,
            token_usage=token_usage,
        )
        for hook in hooks:
            await _invoke_hook(hook, "after_run", hook_ctx, response)
        await emit(
            AgentStreamFrame(
                event_type="complete",
                turn_id=tid,
                agent_name=active_agent.name,
                payload={"output": response.output, "token_usage": token_usage},
            )
        )
        self.span_manager.set_usage(
            span,
            token_usage.get("prompt_tokens", 0),
            token_usage.get("completion_tokens", 0),
        )
        self.span_manager.end_span(span)
        return response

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
        deadline = anyio.current_time() + self.budget.timeout_seconds
        store_owner, sid, tid = await self._resolve_session(turn)
        seq_state = [0]
        all_hooks = (*self.hooks, *turn.hooks)
        active_agent = self._resolve_starting_agent_or_emit(turn.agent_name, send, tid, seq_state[0] + 1)
        self._validate_extra_tools(turn.extra_tools)
        is_streaming = send is not None
        _validate_streaming_options(_resolve_generation_options(active_agent, turn), is_streaming=is_streaming)

        token_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        hook_ctx = HookContext(
            session_id=sid,
            turn_id=tid,
            owner=store_owner,
            agent=active_agent,
            turn=turn,
            messages=[],
            token_usage=token_usage,
            deadline=deadline,
        )

        async def emit(frame: "AgentStreamFrame") -> "None":
            if send is not None:
                await self._emit_through_hooks(send, all_hooks, hook_ctx, frame, seq_state)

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
                active_agent, messages, output_text, token_usage = await self._run_locked_turn(
                    store_owner=store_owner,
                    sid=sid,
                    tid=tid,
                    turn=turn,
                    active_agent=active_agent,
                    deadline=deadline,
                    emit=emit,
                    hook_ctx=hook_ctx,
                    hooks=all_hooks,
                    token_usage=token_usage,
                    is_streaming=is_streaming,
                )
                response = await self._finalize_produce(
                    span=span,
                    sid=sid,
                    tid=tid,
                    active_agent=active_agent,
                    output_text=output_text,
                    messages=messages,
                    token_usage=token_usage,
                    emit=emit,
                    hooks=all_hooks,
                    hook_ctx=hook_ctx,
                )
                span_ended = True
                return response
        except TimeoutError as exc:
            budget_err = BudgetExceededError(f"Turn timed out after {self.budget.timeout_seconds}s")
            self.span_manager.end_span(span, error=budget_err)
            span_ended = True
            self._send_error_frame(send, tid, seq_state[0] + 1, active_agent.name, str(budget_err))
            raise budget_err from exc
        except BudgetExceededError as exc:
            self.span_manager.end_span(span, error=exc)
            span_ended = True
            self._send_error_frame(send, tid, seq_state[0] + 1, active_agent.name, str(exc))
            raise
        except TurnCancelledError:
            self.span_manager.end_span(span)
            span_ended = True
            raise
        except Exception as exc:
            _logger.exception("Unhandled error in agent runtime turn %s", tid)
            self.span_manager.end_span(span, error=exc)
            span_ended = True
            self._send_error_frame(send, tid, seq_state[0] + 1, active_agent.name, "Internal agent error")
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
        hook_ctx: "HookContext",
        hooks: "Sequence[RuntimeHook]",
        token_usage: "dict[str, int]",
        is_streaming: "bool",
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
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
                history = await self.sessions.load(store_owner, sid)
            messages: list[AgentMessage] = list(history) if history is not None else []
            if turn.user_message:
                messages.append(AgentMessage(role="user", content=turn.user_message))
            hook_ctx.messages = messages
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
                for hook in hooks:
                    await _invoke_hook(hook, "before_run", hook_ctx)
            accumulated_text: list[str] = []
            final_agent = await self._execute_turn_loop(
                active_agent=active_agent,
                messages=messages,
                turn=turn,
                tid=tid,
                store_owner=store_owner,
                sid=sid,
                deadline=deadline,
                emit=emit,
                accumulated_text=accumulated_text,
                token_usage=token_usage,
                hook_ctx=hook_ctx,
                hooks=hooks,
                is_streaming=is_streaming,
            )
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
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
        starting_agent = self._resolve_starting_agent(turn.agent_name)
        self._validate_extra_tools(turn.extra_tools)
        _validate_streaming_options(_resolve_generation_options(starting_agent, turn), is_streaming=True)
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

    async def _prepare_model_request(
        self,
        active_agent: "Agent",
        messages: "list[AgentMessage]",
        tools_map: "dict[str, Tool]",
        turn: "TurnRequest",
        deadline: "float",
        hook_ctx: "HookContext",
        hooks: "Sequence[RuntimeHook]",
        *,
        is_streaming: "bool",
    ) -> "ModelHookRequest":
        """Run legacy compaction, `before_model` hooks, dynamic context fallback, and option checks."""
        with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
            messages[:] = await self._apply_compaction(messages)

        model_request = ModelHookRequest(
            system_instruction=active_agent.combined_instructions,
            messages=list(messages),
            tools=list(tools_map.values()),
            options=_resolve_generation_options(active_agent, turn),
        )
        with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
            for hook in hooks:
                updated_req = await _invoke_hook(hook, "before_model", hook_ctx, model_request)
                if updated_req is not None:
                    model_request = updated_req

        if turn.dynamic_context and not hook_ctx.state.get("dynamic_context_handled"):
            base_instruction = model_request.system_instruction or ""
            model_request.system_instruction = f"{turn.dynamic_context}\n\n{base_instruction}"

        _validate_streaming_options(model_request.options, is_streaming=is_streaming)
        return model_request

    @staticmethod
    def _resolve_unary_options(model: ModelClient, options: GenerationOptions | None) -> GenerationOptions | None:
        """Use a non-streaming interaction for deferred turns unless the caller explicitly selected streaming."""
        if options is not None and options.stream is not None:
            return options
        service = options.service_tier if options is not None else None
        if (service or getattr(model, "service_tier", None)) != "deferred":
            return options
        return (
            msgspec.structs.replace(options, stream=False) if options is not None else GenerationOptions(stream=False)
        )

    async def _invoke_model_step(
        self,
        model_client: "ModelClient",
        model_request: "ModelHookRequest",
        deadline: "float",
        active_agent: "Agent",
        tid: "str",
        turn_text: "list[str]",
        tool_calls: "list[ToolCall]",
        token_usage: "dict[str, int]",
        emit: "Callable[[AgentStreamFrame], Awaitable[None]]",
        *,
        total_tool_calls: "int",
        cancel_event: "anyio.Event | None",
        hook_ctx: "HookContext",
        hooks: "Sequence[RuntimeHook]",
    ) -> "ProviderReplay | None":
        """Invoke `stream_turn_with_options`, drain deltas, and dispatch `on_model_error` on failure."""
        try:
            stream_iter = stream_turn_with_options(
                model_client,
                system_instruction=model_request.system_instruction,
                messages=model_request.messages,
                tools=model_request.tools,
                options=model_request.options,
            )
            return await self._drain_stream(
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
                cancel_event=cancel_event,
            )
        except TurnCancelledError:
            raise
        except Exception as exc:
            current_exc: BaseException = exc
            for hook in hooks:
                replacement = await _invoke_hook(hook, "on_model_error", hook_ctx, current_exc)
                if replacement is not None:
                    current_exc = replacement
            if current_exc is exc:
                raise
            raise current_exc from exc

    async def _apply_after_model_hooks(
        self,
        hooks: "Sequence[RuntimeHook]",
        hook_ctx: "HookContext",
        messages: "list[AgentMessage]",
        tool_calls: "list[ToolCall]",
        text: "str",
    ) -> "str":
        """Run `after_model` hooks sequentially and return updated assistant text."""
        current_text = text
        for hook in hooks:
            updated_text = await _invoke_hook(
                hook,
                "after_model",
                hook_ctx,
                messages,
                tool_calls,
                current_text,
            )
            if updated_text is not None:
                current_text = updated_text
        return current_text

    async def _execute_and_seal_tools(
        self,
        tool_calls: "list[ToolCall]",
        tools_map: "dict[str, Tool]",
        turn: "TurnRequest",
        tid: "str",
        active_agent: "Agent",
        messages: "list[AgentMessage]",
        store_owner: "str",
        sid: "str",
        deadline: "float",
        hook_ctx: "HookContext",
        hooks: "Sequence[RuntimeHook]",
    ) -> "tuple[list[ToolResult], list[AgentStreamFrame]]":
        """Execute a tool batch and seal unresolved calls in session storage on cancellation."""
        partial_results: dict[int, ToolResult] = {}
        try:
            with anyio.fail_after(max(deadline - anyio.current_time(), 0.0)):
                return await self._execute_tools(
                    tool_calls,
                    tools_map,
                    turn.context,
                    tid,
                    active_agent,
                    approval_handler=turn.approval_handler,
                    cancel_event=turn.cancel_event,
                    hook_ctx=hook_ctx,
                    hooks=hooks,
                    partial_results=partial_results,
                )
        except TurnCancelledError:
            sealed_results = _seal_cancelled_tool_calls(tool_calls, partial_results)
            messages.append(
                AgentMessage(
                    role="tool",
                    content="",
                    tool_results=sealed_results,
                    agent_name=active_agent.name,
                )
            )
            with anyio.CancelScope(shield=True):
                await self.sessions.save(store_owner, sid, messages)
            raise

    def _handle_empty_tool_calls(
        self,
        *,
        active_agent: "Agent",
        messages: "list[AgentMessage]",
        complete_turn_text: "str",
        turn_replay: "ProviderReplay | None",
        turn_idx: "int",
    ) -> "bool":
        """Record an assistant step without tool calls and return whether the turn is complete."""
        messages.append(
            AgentMessage(
                role="assistant",
                content=complete_turn_text,
                agent_name=active_agent.name,
                provider_replay=turn_replay,
            )
        )
        if active_agent.mode != "task":
            return True
        if turn_idx + 1 < self.budget.max_turns:
            messages.append(
                AgentMessage(
                    role="user",
                    content=(
                        f"Please call the '{FINISH_TASK_TOOL_NAME}' tool to submit "
                        "your final result and complete the task."
                    ),
                )
            )
        return False

    async def _execute_turn_loop(
        self,
        active_agent: Agent,
        messages: list[AgentMessage],
        turn: "TurnRequest",
        tid: str,
        store_owner: "str",
        sid: "str",
        deadline: float,
        emit: Callable[[AgentStreamFrame], Awaitable[None]],
        accumulated_text: list[str],
        token_usage: dict[str, int],
        hook_ctx: "HookContext",
        hooks: "Sequence[RuntimeHook]",
        *,
        is_streaming: "bool",
    ) -> Agent:
        """Run the multi-turn model calling and tool execution loop."""
        total_tool_calls = 0

        for turn_idx in range(self.budget.max_turns):
            if turn.cancel_event is not None and turn.cancel_event.is_set():
                msg = "Turn cancelled"
                raise TurnCancelledError(msg)

            hook_ctx.agent = active_agent
            tools_map = self._build_tools_map(active_agent, turn.extra_tools)
            model_request = await self._prepare_model_request(
                active_agent,
                messages,
                tools_map,
                turn,
                deadline,
                hook_ctx,
                hooks,
                is_streaming=is_streaming,
            )

            turn_text: list[str] = []
            tool_calls: list[ToolCall] = []
            model_client = self._resolve_model(active_agent)
            if not is_streaming:
                model_request.options = self._resolve_unary_options(model_client, model_request.options)
            turn_replay = await self._invoke_model_step(
                model_client,
                model_request,
                deadline,
                active_agent,
                tid,
                turn_text,
                tool_calls,
                token_usage,
                emit,
                total_tool_calls=total_tool_calls,
                cancel_event=turn.cancel_event,
                hook_ctx=hook_ctx,
                hooks=hooks,
            )

            original_text = "".join(turn_text)
            complete_turn_text = await self._apply_after_model_hooks(
                hooks,
                hook_ctx,
                messages,
                tool_calls,
                original_text,
            )
            if complete_turn_text != original_text:
                turn_replay = None
            if complete_turn_text:
                accumulated_text.append(complete_turn_text)

            if not tool_calls:
                if self._handle_empty_tool_calls(
                    active_agent=active_agent,
                    messages=messages,
                    complete_turn_text=complete_turn_text,
                    turn_replay=turn_replay,
                    turn_idx=turn_idx,
                ):
                    return active_agent
                continue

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

            tool_results, result_frames = await self._execute_and_seal_tools(
                tool_calls,
                tools_map,
                turn,
                tid,
                active_agent,
                messages,
                store_owner,
                sid,
                deadline,
                hook_ctx,
                hooks,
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

            if active_agent.mode == "task":
                finish_output = _extract_finish_task_output(tool_calls, tool_results)
                if finish_output is not None:
                    if not "".join(accumulated_text) and finish_output:
                        accumulated_text.append(finish_output)
                    return active_agent

            if active_agent.mode == "single_turn":
                return active_agent

            new_agent, transfer_frame = _check_agent_transfer(self.target, active_agent, tool_calls, tool_results, tid)
            if new_agent is not None:
                active_agent = new_agent
                hook_ctx.agent = active_agent
            if transfer_frame is not None:
                await emit(transfer_frame)

        msg = f"Turn budget exceeded (max_turns={self.budget.max_turns})"
        raise BudgetExceededError(msg)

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

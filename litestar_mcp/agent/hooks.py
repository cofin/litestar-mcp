"""Built-in composable lifecycle hooks for `AgentRuntime`."""

import hashlib
import hmac
import inspect
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import anyio
import msgspec

from litestar_mcp.agent.spec import FINISH_TASK_TOOL_NAME, AgentMessage
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT
from litestar_mcp.core.serialization import encode_json
from litestar_mcp.core.tools import Tool, ToolResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from litestar_mcp.agent.classifiers._types import Answer, Classifier, Question
    from litestar_mcp.agent.models import GenerationOptions, ModelClient
    from litestar_mcp.agent.runtime import HookContext, HookSuppress, ModelHookRequest, TurnResponse
    from litestar_mcp.core.tools import ToolCall

__all__ = (
    "ClassifierToolGate",
    "CompactionHook",
    "ContextFilterHook",
    "ModelConsultTool",
    "OutputScreeningHook",
    "ReflectAndRetryHook",
    "ToolCallIntegrityHook",
)

_MAX_SUMMARY_LINES = 20
_MAX_SUMMARY_SNIPPET = 160
_TOOL_INTEGRITY_ERROR = "Tool call integrity verification failed"
_HMAC_STATE_KEY = "_tool_call_integrity_hmacs"
_RETRY_COUNTS_STATE_KEY = "_reflect_and_retry_counts"
_HANDLED_ERRORS_STATE_KEY = "_reflect_and_retry_handled_ids"
_SCREENING_BUFFER_STATE_KEY = "_output_screening_buffers"
_logger = logging.getLogger(__name__)


def _split_leading_system(messages: "Sequence[AgentMessage]") -> "tuple[list[AgentMessage], list[AgentMessage]]":
    """Split contiguous leading system messages from the remaining conversation history."""
    idx = 0
    total = len(messages)
    while idx < total and messages[idx].role == "system":
        idx += 1
    return list(messages[:idx]), list(messages[idx:])


def _group_atomic_messages(messages: "Sequence[AgentMessage]") -> "list[list[AgentMessage]]":
    """Group assistant tool-call messages with their immediately following tool-result messages."""
    groups: list[list[AgentMessage]] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        if msg.role == "assistant" and msg.tool_calls:
            group = [msg]
            next_idx = idx + 1
            while next_idx < total and messages[next_idx].role == "tool":
                group.append(messages[next_idx])
                next_idx += 1
            groups.append(group)
            idx = next_idx
            continue
        groups.append([msg])
        idx += 1
    return groups


def _estimate_message_tokens(message: "AgentMessage") -> "int":
    """Estimate approximate token count for a single `AgentMessage`."""
    char_count = len(message.role) + len(message.content)
    for part in message.parts:
        if part.text:
            char_count += len(part.text)
        if part.uri:
            char_count += len(part.uri)
        if part.data is not None:
            char_count += len(part.data)
    if message.tool_calls:
        char_count += len(encode_json(message.tool_calls))
    if message.tool_results:
        char_count += len(encode_json(message.tool_results))
    return max(1, char_count // 4)


def _default_summarize(messages: "Sequence[AgentMessage]") -> "str":
    """Build a deterministic compact summary of earlier conversation messages."""
    lines: list[str] = []
    for msg in messages[:_MAX_SUMMARY_LINES]:
        segments: list[str] = []
        if msg.content:
            snippet = " ".join(msg.content.split())
            if len(snippet) > _MAX_SUMMARY_SNIPPET:
                snippet = f"{snippet[: _MAX_SUMMARY_SNIPPET - 3]}..."
            segments.append(snippet)
        if msg.tool_calls:
            call_names = ", ".join(call.name for call in msg.tool_calls)
            segments.append(f"tool_calls=[{call_names}]")
        if msg.tool_results:
            result_names = ", ".join(res.name for res in msg.tool_results)
            segments.append(f"tool_results=[{result_names}]")
        detail = " ".join(segments) if segments else "(empty)"
        lines.append(f"- {msg.role}: {detail}")
    if len(messages) > _MAX_SUMMARY_LINES:
        omitted = len(messages) - _MAX_SUMMARY_LINES
        lines.append(f"- ... ({omitted} additional message(s) omitted)")
    return f"Summary of {len(messages)} earlier messages:\n" + "\n".join(lines)


class _BaseRuntimeHook:
    """Default no-op `RuntimeHook` base avoiding runtime imports from `runtime.py`."""

    __slots__ = ()

    def before_run(self, ctx: "HookContext") -> "Awaitable[None] | None":
        """Run once after session history loads and before the turn loop starts."""
        del ctx
        return None

    def before_model(
        self,
        ctx: "HookContext",
        request: "ModelHookRequest",
    ) -> "Awaitable[ModelHookRequest | None] | ModelHookRequest | None":
        """Inspect or replace the `ModelHookRequest` before invoking the model client."""
        del ctx, request
        return None

    def after_model(
        self,
        ctx: "HookContext",
        messages: "list[AgentMessage]",
        tool_calls: "list[ToolCall]",
        text: "str",
    ) -> "Awaitable[str | None] | str | None":
        """Inspect model output or return replacement assistant text for the step."""
        del ctx, messages, tool_calls, text
        return None

    def on_model_error(
        self,
        ctx: "HookContext",
        error: "BaseException",
    ) -> "Awaitable[BaseException | None] | BaseException | None":
        """Inspect or transform an exception raised during model streaming."""
        del ctx, error
        return None

    def before_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        tool: "Tool | None",
    ) -> "Awaitable[ToolCall | ToolResult | None] | ToolCall | ToolResult | None":
        """Inspect, rewrite, or short-circuit a tool call before execution."""
        del ctx, call, tool
        return None

    def after_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        result: "ToolResult",
    ) -> "Awaitable[ToolResult | None] | ToolResult | None":
        """Inspect or replace a tool execution result before emission and persistence."""
        del ctx, call, result
        return None

    def on_tool_error(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        error: "BaseException",
    ) -> "Awaitable[ToolResult | None] | ToolResult | None":
        """Recover from an uncaught tool execution exception by returning a `ToolResult`."""
        del ctx, call, error
        return None

    def after_run(self, ctx: "HookContext", response: "TurnResponse") -> "Awaitable[None] | None":
        """Run once after the turn completes and the `TurnResponse` is assembled."""
        del ctx, response
        return None

    def on_event(
        self,
        ctx: "HookContext",
        frame: "AgentStreamFrame",
    ) -> "Awaitable[Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None] | Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None":
        """Inspect, transform, expand, or suppress a streamed `AgentStreamFrame`."""
        del ctx, frame
        return None


@dataclass(slots=True)
class ContextFilterHook(_BaseRuntimeHook):
    """Prunes transient model history pair-safely and injects transient dynamic context."""

    max_messages: "int | None" = None
    """Optional maximum number of non-transient messages retained in the model request."""
    include_dynamic_context: "bool" = True
    """Whether to append `TurnRequest.dynamic_context` as a transient user message."""
    keep_system: "bool" = True
    """Whether leading `system` messages are preserved ahead of pruned history."""

    def __post_init__(self) -> "None":
        """Validate message retention bounds."""
        if self.max_messages is not None and (isinstance(self.max_messages, bool) or self.max_messages < 0):
            msg = f"max_messages must be a non-negative integer or None, got {self.max_messages!r}"
            raise ValueError(msg)

    def before_model(self, ctx: "HookContext", request: "ModelHookRequest") -> "ModelHookRequest":
        """Filter messages without splitting tool pairs and inject transient dynamic context."""
        if self.keep_system:
            leading_system, rest = _split_leading_system(request.messages)
        else:
            leading_system, rest = [], list(request.messages)

        if self.max_messages is not None:
            budget = max(self.max_messages - len(leading_system), 0)
            groups = _group_atomic_messages(rest)
            kept_groups: list[list[AgentMessage]] = []
            kept_count = 0
            for group in reversed(groups):
                if kept_count + len(group) > budget:
                    break
                kept_groups.append(group)
                kept_count += len(group)
            kept_groups.reverse()
            rest = [message for group in kept_groups for message in group]

        filtered_messages = [*leading_system, *rest]
        if self.include_dynamic_context and ctx.turn.dynamic_context:
            dynamic_value = ctx.turn.dynamic_context
            dynamic_text = (
                dynamic_value if isinstance(dynamic_value, str) else encode_json(dynamic_value).decode("utf-8")
            )
            filtered_messages.append(AgentMessage(role="user", content=dynamic_text))
            ctx.state["dynamic_context_handled"] = True

        return replace(request, messages=filtered_messages)


@dataclass(slots=True)
class CompactionHook(_BaseRuntimeHook):
    """Summarizes older message prefixes pair-safely when count or token thresholds are exceeded."""

    max_messages: "int" = 40
    """Message count threshold above which earlier history is compacted."""
    max_estimated_tokens: "int | None" = None
    """Optional estimated token threshold above which earlier history is compacted."""
    preserve_recent: "int" = 6
    """Target count of most-recent non-system messages preserved verbatim."""
    summarizer: "Callable[[Sequence[AgentMessage]], Awaitable[str] | str] | None" = None
    """Optional custom sync or async summarizer callable receiving compacted prefix messages."""

    def __post_init__(self) -> "None":
        """Validate compaction threshold and retention settings."""
        if isinstance(self.max_messages, bool) or self.max_messages < 0:
            msg = f"max_messages must be a non-negative integer, got {self.max_messages!r}"
            raise ValueError(msg)
        if self.max_estimated_tokens is not None and (
            isinstance(self.max_estimated_tokens, bool) or self.max_estimated_tokens < 0
        ):
            msg = f"max_estimated_tokens must be a non-negative integer or None, got {self.max_estimated_tokens!r}"
            raise ValueError(msg)
        if isinstance(self.preserve_recent, bool) or self.preserve_recent < 0:
            msg = f"preserve_recent must be a non-negative integer, got {self.preserve_recent!r}"
            raise ValueError(msg)

    async def _summarize(self, prefix_messages: "Sequence[AgentMessage]") -> "str":
        """Invoke the configured summarizer or fall back to deterministic message summarization."""
        if self.summarizer is None:
            return _default_summarize(prefix_messages)
        result = self.summarizer(prefix_messages)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _compact(self, messages: "Sequence[AgentMessage]") -> "list[AgentMessage]":
        """Compact an older prefix into one summary message while keeping recent groups atomic."""
        msg_list = list(messages)
        exceeds_messages = len(msg_list) > self.max_messages
        exceeds_tokens = (
            self.max_estimated_tokens is not None
            and sum(_estimate_message_tokens(msg) for msg in msg_list) > self.max_estimated_tokens
        )
        if not (exceeds_messages or exceeds_tokens):
            return msg_list

        leading_system, rest = _split_leading_system(msg_list)
        groups = _group_atomic_messages(rest)
        if not groups:
            return msg_list

        recent_groups: list[list[AgentMessage]] = []
        recent_count = 0
        for group in reversed(groups):
            if recent_count + len(group) > self.preserve_recent:
                break
            recent_groups.append(group)
            recent_count += len(group)
        if not recent_groups and self.preserve_recent > 0 and len(groups) > 1:
            recent_groups.append(groups[-1])
        recent_groups.reverse()

        prefix_group_count = len(groups) - len(recent_groups)
        prefix_messages = [message for group in groups[:prefix_group_count] for message in group]
        recent_messages = [message for group in recent_groups for message in group]
        if not prefix_messages:
            return msg_list

        summary_text = await self._summarize(prefix_messages)
        summary_message = AgentMessage(role="user", content=summary_text)
        return [*leading_system, summary_message, *recent_messages]

    async def before_model(self, ctx: "HookContext", request: "ModelHookRequest") -> "ModelHookRequest":
        """Compact `request.messages` before model invocation when thresholds are exceeded."""
        del ctx
        compacted = await self._compact(request.messages)
        return replace(request, messages=compacted)

    async def __call__(self, messages: "list[AgentMessage]") -> "list[AgentMessage]":
        """Satisfy the `AgentRuntime(compaction_hook=...)` callable contract."""
        return await self._compact(messages)


@dataclass(slots=True)
class ReflectAndRetryHook(_BaseRuntimeHook):
    """Converts tool failures into structured retry guidance until `max_retries` is exhausted."""

    max_retries: "int" = 2
    """Maximum number of retryable error responses emitted per `(turn_id, tool_name)`."""
    retryable_exceptions: "tuple[type[BaseException], ...]" = (Exception,)
    """Exception classes handled in `on_tool_error` when bypassing `execute_tool_calls`."""

    def __post_init__(self) -> "None":
        """Validate `max_retries` is non-negative."""
        if isinstance(self.max_retries, bool) or self.max_retries < 0:
            msg = f"max_retries must be a non-negative integer, got {self.max_retries!r}"
            raise ValueError(msg)

    def _build_retry_result(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        error_text: "str",
    ) -> "ToolResult":
        """Update per-turn tool failure counts and return structured retry guidance."""
        counts: dict[tuple[str, str], int] = ctx.state.setdefault(_RETRY_COUNTS_STATE_KEY, {})
        key = (ctx.turn_id, call.name)
        prior_failures = counts.get(key, 0)
        if prior_failures < self.max_retries:
            attempts_remaining = self.max_retries - prior_failures
            counts[key] = prior_failures + 1
            retryable = True
            guidance = (
                f"Tool '{call.name}' failed: {error_text}. "
                f"Adjust arguments and retry ({attempts_remaining} attempt(s) remaining)."
            )
        else:
            attempts_remaining = 0
            retryable = False
            guidance = (
                f"Tool '{call.name}' failed and exhausted max_retries ({self.max_retries}): "
                f"{error_text}. Do not retry this tool."
            )
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            content={
                "error": error_text,
                "retryable": retryable,
                "attempts_remaining": attempts_remaining,
                "guidance": guidance,
            },
            is_error=True,
        )

    def after_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        result: "ToolResult",
    ) -> "ToolResult | None":
        """Transform failed `ToolResult` entries into structured retry reflection payloads."""
        if not result.is_error:
            return None
        handled_ids: set[int] = ctx.state.setdefault(_HANDLED_ERRORS_STATE_KEY, set())
        if id(result) in handled_ids:
            handled_ids.discard(id(result))
            return None
        error_text = result.error or "Unknown tool error"
        return self._build_retry_result(ctx, call, error_text)

    def on_tool_error(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        error: "BaseException",
    ) -> "ToolResult | None":
        """Recover from uncaught retryable exceptions with structured retry guidance."""
        if not isinstance(error, self.retryable_exceptions):
            return None
        recovered = self._build_retry_result(ctx, call, str(error) or type(error).__name__)
        handled_ids: set[int] = ctx.state.setdefault(_HANDLED_ERRORS_STATE_KEY, set())
        handled_ids.add(id(recovered))
        return recovered


@dataclass(slots=True)
class ToolCallIntegrityHook(_BaseRuntimeHook):
    """Signs model-emitted tool calls with HMAC-SHA256 and verifies them before execution."""

    secret: "bytes | str"
    """Shared secret normalized to `bytes` used to compute HMAC-SHA256 tool call signatures."""
    _secret_bytes: "bytes" = field(init=False, repr=False)

    def __post_init__(self) -> "None":
        """Normalize `secret` to `bytes` and reject empty values."""
        normalized = self.secret.encode("utf-8") if isinstance(self.secret, str) else bytes(self.secret)
        if not normalized:
            msg = "ToolCallIntegrityHook secret must be non-empty"
            raise ValueError(msg)
        self.secret = normalized
        self._secret_bytes = normalized

    def _compute_signature(self, call: "ToolCall") -> "str":
        """Compute canonical HMAC-SHA256 digest over a `ToolCall` identity and arguments."""
        payload = encode_json(
            {
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
            }
        )
        return hmac.new(self._secret_bytes, payload, hashlib.sha256).hexdigest()

    def after_model(
        self,
        ctx: "HookContext",
        messages: "list[AgentMessage]",
        tool_calls: "list[ToolCall]",
        text: "str",
    ) -> "None":
        """Record HMAC-SHA256 signatures for every `ToolCall` emitted by the model."""
        del messages, text
        signatures: dict[tuple[str, str], str] = ctx.state.setdefault(_HMAC_STATE_KEY, {})
        for call in tool_calls:
            signatures[(ctx.turn_id, call.call_id)] = self._compute_signature(call)

    def before_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        tool: "Tool | None",
    ) -> "ToolResult | None":
        """Verify tool call signature in constant time, blocking missing or tampered calls."""
        del tool
        signatures: dict[tuple[str, str], str] = ctx.state.get(_HMAC_STATE_KEY, {})
        expected = signatures.get((ctx.turn_id, call.call_id))
        if expected is None or not hmac.compare_digest(expected, self._compute_signature(call)):
            return ToolResult(
                call_id=call.call_id,
                name=call.name,
                content={"error": _TOOL_INTEGRITY_ERROR},
                is_error=True,
            )
        return None


@dataclass(slots=True)
class ClassifierToolGate(_BaseRuntimeHook):
    """Gates tool calls with a `Classifier` check before execution, failing closed on rejection or error."""

    classifier: "Classifier"
    """Classifier backend used to evaluate pending tool calls."""
    question_builder: "Callable[[ToolCall, HookContext], Any] | str"
    """Static binary prompt string or callable returning a `Question` or mapping of questions."""
    allowed_labels: "frozenset[str] | None" = None
    """Optional set of permitted `ChoiceAnswer.choice` labels."""
    min_score: "float | None" = None
    """Optional minimum permitted `ScoreAnswer.score` threshold."""
    tool_names: "frozenset[str] | None" = None
    """Optional subset of tool names gated by this hook; `None` checks all tools."""
    reject_message: "str" = "Tool call rejected by classifier check"
    """Error message returned in the short-circuited `ToolResult` when rejected."""

    def __post_init__(self) -> "None":
        """Validate `question_builder` and `min_score` configuration."""
        raw_builder: object = self.question_builder
        if not isinstance(raw_builder, str) and not callable(raw_builder):
            msg = "question_builder must be a prompt string or callable"
            raise TypeError(msg)
        if self.min_score is not None and (
            type(self.min_score) not in (int, float) or not math.isfinite(self.min_score)
        ):
            msg = f"min_score must be a float or None, got {self.min_score!r}"
            raise ValueError(msg)

    async def _build_questions(self, call: "ToolCall", ctx: "HookContext") -> "dict[str, Question]":
        """Build classifier questions from `question_builder` for a pending tool call."""
        from litestar_mcp.agent.classifiers._types import Binary, Choice, Score

        if isinstance(self.question_builder, str):
            return {"allow": Binary(instructions=self.question_builder)}

        built = self.question_builder(call, ctx)
        if inspect.isawaitable(built):
            built = await built
        if isinstance(built, Mapping):
            return dict(built)
        if isinstance(built, (Binary, Choice, Score)):
            return {"allow": built}
        if isinstance(built, str):
            return {"allow": Binary(instructions=built)}
        msg = f"question_builder must return a Question, Mapping, or str, got {type(built).__name__}"
        raise TypeError(msg)

    def _is_answer_allowed(self, question: "Question", answer: "Answer") -> "bool":
        """Require an answer of the requested kind before applying the tool policy."""
        from litestar_mcp.agent.classifiers._types import Binary, BinaryAnswer, Choice, ChoiceAnswer, ScoreAnswer

        if isinstance(question, Binary):
            return isinstance(answer, BinaryAnswer) and answer.passed and question.threshold <= answer.probability <= 1
        if isinstance(question, Choice):
            return (
                isinstance(answer, ChoiceAnswer)
                and answer.choice in question.labels
                and (self.allowed_labels is None or answer.choice in self.allowed_labels)
            )
        return (
            isinstance(answer, ScoreAnswer)
            and 0 <= answer.score <= len(question.levels) - 1
            and (self.min_score is None or answer.score >= self.min_score)
        )

    def _reject_result(self, call: "ToolCall") -> "ToolResult":
        """Build a standardized error `ToolResult` blocking tool execution."""
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            content={"error": self.reject_message},
            is_error=True,
        )

    async def before_tool(
        self,
        ctx: "HookContext",
        call: "ToolCall",
        tool: "Tool | None",
    ) -> "ToolCall | ToolResult | None":
        """Evaluate the pending tool call against `classifier` and fail closed on rejection or error."""
        del tool
        if self.tool_names is not None and call.name not in self.tool_names:
            return None

        payload = encode_json({"tool": call.name, "arguments": call.arguments}).decode("utf-8")
        try:
            questions = await self._build_questions(call, ctx)
            if not questions:
                return self._reject_result(call)
            response = await self.classifier.classify(payload, questions)
            allowed = response.answers.keys() == questions.keys() and all(
                self._is_answer_allowed(question, response.answers[key]) for key, question in questions.items()
            )
        except Exception:
            _logger.warning("Classifier tool gate failed for %s; failing closed", call.name, exc_info=True)
            return self._reject_result(call)

        if not allowed:
            return self._reject_result(call)
        return None


@dataclass(slots=True)
class OutputScreeningHook(_BaseRuntimeHook):
    """Buffers streamed text deltas and screens both streaming and non-streaming assistant output."""

    screener: "Callable[[str, HookContext], Awaitable[bool | str] | bool | str]"
    """Sync or async callable returning `True` to allow, `False` to redact, or a replacement string."""
    buffer_chars: "int" = 128
    """Minimum buffered character count before evaluating streamed delta chunks."""
    redact_replacement: "str" = "[REDACTED]"
    """Replacement text substituted when `screener` returns `False`."""

    def __post_init__(self) -> "None":
        """Validate `buffer_chars` is a non-negative integer."""
        if isinstance(self.buffer_chars, bool) or self.buffer_chars < 0:
            msg = f"buffer_chars must be a non-negative integer, got {self.buffer_chars!r}"
            raise ValueError(msg)

    async def _evaluate_screener(self, text: "str", ctx: "HookContext") -> "bool | str":
        """Invoke `screener` on `text` and validate the return type."""
        outcome: Any = self.screener(text, ctx)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if isinstance(outcome, (bool, str)):
            return outcome
        msg = f"OutputScreeningHook screener must return bool or str, got {type(outcome).__name__}"
        raise TypeError(msg)

    async def _screen_text(self, text: "str", ctx: "HookContext") -> "str":
        """Return screened replacement text for a chunk evaluated by `screener`."""
        outcome = await self._evaluate_screener(text, ctx)
        if isinstance(outcome, bool):
            return text if outcome else self.redact_replacement
        return outcome

    async def _on_delta_frame(
        self,
        ctx: "HookContext",
        frame: "AgentStreamFrame",
        buffers: "dict[str, str]",
    ) -> "AgentStreamFrame | HookSuppress | None":
        """Buffer a `delta` frame until `buffer_chars` and return a screened frame when ready."""
        from litestar_mcp.agent.runtime import HookSuppress

        chunk = frame.text or ""
        if not chunk and frame.turn_id not in buffers:
            return None
        buffered = buffers.get(frame.turn_id, "") + chunk
        if len(buffered) < self.buffer_chars:
            buffers[frame.turn_id] = buffered
            return HookSuppress()
        buffers.pop(frame.turn_id, None)
        if not buffered:
            return None
        screened = await self._screen_text(buffered, ctx)
        return msgspec.structs.replace(frame, text=screened)

    async def _on_terminal_frame(
        self,
        ctx: "HookContext",
        frame: "AgentStreamFrame",
        buffers: "dict[str, str]",
    ) -> "list[AgentStreamFrame] | None":
        """Flush and screen any buffered tail text ahead of `complete` or `tool_call`."""
        buffered = buffers.pop(frame.turn_id, "")
        if not buffered:
            return None
        screened = await self._screen_text(buffered, ctx)
        flushed = AgentStreamFrame(
            event_type="delta",
            turn_id=frame.turn_id,
            agent_name=frame.agent_name or ctx.agent.name,
            text=screened,
        )
        return [flushed, frame]

    async def on_event(
        self,
        ctx: "HookContext",
        frame: "AgentStreamFrame",
    ) -> "Sequence[AgentStreamFrame] | AgentStreamFrame | HookSuppress | None":
        """Buffer delta frames until `buffer_chars`, screening chunks and flushing before terminal frames."""
        buffers: dict[str, str] = ctx.state.setdefault(_SCREENING_BUFFER_STATE_KEY, {})
        if frame.event_type == "delta":
            return await self._on_delta_frame(ctx, frame, buffers)
        if frame.event_type == "tool_call" and ctx.agent.mode == "task" and frame.tool_name == FINISH_TASK_TOOL_NAME:
            frame = msgspec.structs.replace(frame, payload=None)
            return await self._on_terminal_frame(ctx, frame, buffers) or frame
        if frame.event_type in {"complete", "tool_call"}:
            return await self._on_terminal_frame(ctx, frame, buffers)
        return None

    async def after_tool(self, ctx: "HookContext", call: "ToolCall", result: "ToolResult") -> "ToolResult | None":
        """Screen task results before the runtime uses them as assistant output."""
        if ctx.agent.mode != "task" or result.name != FINISH_TASK_TOOL_NAME or result.is_error:
            return None
        value = result.content if result.content is not None else call.arguments
        text = value if isinstance(value, str) else encode_json(value).decode("utf-8")
        screened = await self._screen_text(text, ctx)
        if screened == text:
            return None
        assistant = ctx.messages[-1]
        assistant.provider_replay = None
        assistant.tool_calls = [
            msgspec.structs.replace(item, arguments={"result": screened}) if item.call_id == call.call_id else item
            for item in assistant.tool_calls
        ]
        return msgspec.structs.replace(result, content=screened)

    async def after_model(
        self,
        ctx: "HookContext",
        messages: "list[AgentMessage]",
        tool_calls: "list[ToolCall]",
        text: "str",
    ) -> "str | None":
        """Screen completed assistant text so non-streaming turns also enforce output policy."""
        del messages, tool_calls
        if not text:
            return None
        outcome = await self._evaluate_screener(text, ctx)
        if isinstance(outcome, bool):
            return None if outcome else self.redact_replacement
        return outcome


@dataclass(slots=True)
class ModelConsultTool:
    """Callable helper wrapping a secondary `ModelClient` as an executable `Tool`."""

    model: "ModelClient"
    """Secondary `ModelClient` queried when the consult tool is invoked."""
    name: "str" = "consult_model"
    """Tool name exposed to agents when converted via `to_tool()`."""
    description: "str" = "Consult a secondary model for focused analysis."
    """Tool description advertised to the calling agent's model."""
    system_instruction: "str | None" = None
    """Optional system instruction sent to the secondary model client."""
    options: "GenerationOptions | None" = None
    """Optional per-turn generation options forwarded via `stream_turn_with_options`."""

    async def __call__(self, prompt: str, context: str = "") -> str:
        """Query the secondary model with `prompt` and optional `context`.

        Args:
            prompt: Focused question or task for the secondary model.
            context: Optional background context prepended to the prompt.

        Returns:
            Concatenated text deltas produced by the secondary model.
        """
        from litestar_mcp.agent.models import stream_turn_with_options

        content = f"{context}\n\n{prompt}" if context else prompt
        messages = [AgentMessage(role="user", content=content)]
        stream_iter = stream_turn_with_options(
            self.model,
            system_instruction=self.system_instruction,
            messages=messages,
            tools=[],
            options=self.options,
        )
        chunks: list[str] = []
        try:
            chunks = [delta.text async for delta in stream_iter if delta.event_type == "delta" and delta.text]
        finally:
            aclose_fn = getattr(stream_iter, "aclose", None)
            if callable(aclose_fn):
                with anyio.CancelScope(shield=True), anyio.move_on_after(DEFAULT_STREAM_CLEANUP_TIMEOUT):
                    res = aclose_fn()
                    if inspect.isawaitable(res):
                        await res
        return "".join(chunks)

    def to_tool(self) -> "Tool":
        """Wrap this consult helper as an executable `Tool`."""
        return Tool(
            self.__call__,
            name=self.name,
            description=self.description,
        )

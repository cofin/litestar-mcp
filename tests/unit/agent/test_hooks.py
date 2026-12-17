"""Unit tests for built-in AgentRuntime lifecycle hooks."""

import contextlib
import sys
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import Any

import pytest

from litestar_mcp.agent.classifiers._types import (
    BinaryAnswer,
    Choice,
    ChoiceAnswer,
    ClassifierResponse,
    Question,
    RefusalAnswer,
    Score,
    ScoreAnswer,
)
from litestar_mcp.agent.hooks import (
    ClassifierToolGate,
    CompactionHook,
    ContextFilterHook,
    ModelConsultTool,
    OutputScreeningHook,
    ReflectAndRetryHook,
    ToolCallIntegrityHook,
)
from litestar_mcp.agent.models import GenerationOptions, MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import (
    AgentRuntime,
    HookContext,
    ModelHookRequest,
    RuntimeHook,
    TurnRequest,
)
from litestar_mcp.agent.sessions import MemorySessionStore
from litestar_mcp.agent.spec import Agent, AgentMessage, ProviderReplay
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.core.tools import Tool, ToolCall, ToolResult, tool


@tool(description="Add one to an integer.")
def increment(value: int) -> int:
    """Return value plus one."""
    return value + 1


@tool(description="Fail when negative.")
def positive_only(value: int) -> int:
    """Return value or raise ValueError when negative."""
    if value < 0:
        msg = "negative input rejected"
        raise ValueError(msg)
    return value


class _RecordingClient:
    """Minimal model client capturing system instructions and messages sent per step."""

    def __init__(self, responses: list[list[ModelDelta]]) -> None:
        self.responses = list(responses)
        self.recorded_requests: list[tuple[str | None, list[AgentMessage]]] = []

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[ModelDelta]:
        del tools, options
        self.recorded_requests.append((system_instruction, list(messages)))
        deltas = self.responses.pop(0) if self.responses else [ModelDelta(event_type="delta", text="done")]
        for delta in deltas:
            yield delta


class _FakeClassifier:
    """Minimal structural Classifier for offline gate testing."""

    def __init__(self, outcome: ClassifierResponse | BaseException) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, dict[str, Question]]] = []

    async def classify(self, content: str, questions: Mapping[str, Question]) -> ClassifierResponse:
        self.calls.append((content, dict(questions)))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@contextlib.contextmanager
def _isolated_hook_imports() -> Iterator[None]:
    """Temporarily pop hooks, classifiers, and runtime modules, restoring them in finally."""
    prefixes = ("litestar_mcp.agent.hooks", "litestar_mcp.agent.classifiers", "litestar_mcp.agent.runtime")
    saved = {name: sys.modules[name] for name in list(sys.modules) if name.startswith(prefixes)}
    for name in saved:
        sys.modules.pop(name, None)
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name.startswith(prefixes):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


@pytest.mark.parametrize(
    "hook",
    [
        ContextFilterHook(),
        CompactionHook(),
        ReflectAndRetryHook(),
        ToolCallIntegrityHook(secret="test-token-placeholder"),
        ClassifierToolGate(
            classifier=_FakeClassifier(
                ClassifierResponse(answers={"allow": BinaryAnswer(probability=1.0, passed=True)})
            ),
            question_builder="Allow tool call?",
        ),
        OutputScreeningHook(screener=lambda _text, _ctx: True),
    ],
)
def test_builtin_hooks_satisfy_runtime_hook_protocol(hook: RuntimeHook) -> None:
    """All built-in hook classes structurally satisfy RuntimeHook."""
    assert isinstance(hook, RuntimeHook)


def test_hooks_import_keeps_classifiers_and_runtime_lazy() -> None:
    """Importing litestar_mcp.agent.hooks does not eagerly import classifiers or runtime."""
    with _isolated_hook_imports():
        import litestar_mcp.agent.hooks as hooks_mod

        assert hasattr(hooks_mod, "ClassifierToolGate")
        assert hasattr(hooks_mod, "OutputScreeningHook")
        assert hasattr(hooks_mod, "ModelConsultTool")
        assert "litestar_mcp.agent.classifiers" not in sys.modules
        assert "litestar_mcp.agent.classifiers._types" not in sys.modules
        assert "litestar_mcp.agent.runtime" not in sys.modules


@pytest.mark.parametrize(
    ("max_messages", "keep_system", "expected_contents"),
    [
        (None, True, ["sys", "u1", "a1", "t1", "u2"]),
        (4, True, ["sys", "a1", "t1", "u2"]),
        (3, True, ["sys", "u2"]),
        (2, True, ["sys", "u2"]),
        (2, False, ["u2"]),
        (3, False, ["a1", "t1", "u2"]),
    ],
)
def test_context_filter_hook_pair_safe_pruning(
    max_messages: int | None,
    keep_system: bool,
    expected_contents: list[str],
) -> None:
    """ContextFilterHook prunes to max_messages without splitting assistant tool calls from tool results."""
    history = [
        AgentMessage(role="system", content="sys"),
        AgentMessage(role="user", content="u1"),
        AgentMessage(
            role="assistant",
            content="a1",
            tool_calls=[ToolCall(name="increment", call_id="c1", arguments={"value": 1})],
        ),
        AgentMessage(
            role="tool",
            content="t1",
            tool_results=[ToolResult(call_id="c1", name="increment", content=2)],
        ),
        AgentMessage(role="user", content="u2"),
    ]
    agent = Agent(name="ctx_bot", instructions="Base rules")
    ctx = HookContext(
        session_id="s1",
        turn_id="t1",
        owner="anonymous",
        agent=agent,
        turn=TurnRequest(user_message="u2"),
        messages=list(history),
    )
    req = ModelHookRequest(system_instruction="Base rules", messages=list(history), tools=[])
    hook = ContextFilterHook(max_messages=max_messages, keep_system=keep_system)
    filtered = hook.before_model(ctx, req)
    assert [msg.content for msg in filtered.messages] == expected_contents
    assert [msg.content for msg in ctx.messages] == ["sys", "u1", "a1", "t1", "u2"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("include_dynamic_context", "dynamic_context", "expected_system", "expected_tail_content"),
    [
        (True, "LIVE_CTX", "Base rules", "LIVE_CTX"),
        (True, {"tenant": "acme"}, "Base rules", '{"tenant":"acme"}'),
        (False, "LIVE_CTX", "LIVE_CTX\n\nBase rules", "go"),
    ],
)
async def test_context_filter_hook_dynamic_context_preserves_system_and_history(
    include_dynamic_context: bool,
    dynamic_context: str | dict[str, Any],
    expected_system: str,
    expected_tail_content: str,
) -> None:
    """ContextFilterHook keeps system_instruction and session history clean when injecting dynamic_context."""
    client = _RecordingClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="increment", call_id="c1", arguments={"value": 4})],
            [ModelDelta(event_type="delta", text="5")],
        ]
    )
    sessions = MemorySessionStore()
    agent = Agent(name="cache_bot", instructions="Base rules", tools=[increment], model=client)
    hook = ContextFilterHook(include_dynamic_context=include_dynamic_context)
    runtime = AgentRuntime(target=agent, sessions=sessions, hooks=[hook])

    response = await runtime.run_turn(
        TurnRequest(session_id="sess-ctx", user_message="go", dynamic_context=dynamic_context)
    )

    assert response.output == "5"
    assert len(client.recorded_requests) == 2
    assert client.recorded_requests[0][0] == expected_system
    assert client.recorded_requests[1][0] == expected_system
    assert client.recorded_requests[0][1][-1].role == "user"
    assert client.recorded_requests[0][1][-1].content == expected_tail_content
    assert client.recorded_requests[1][1][-1].content == (expected_tail_content if include_dynamic_context else "")
    stored = await sessions.load("anonymous", response.session_id)
    assert stored is not None
    assert [m.role for m in stored] == ["user", "assistant", "tool", "assistant"]
    assert all(m.content not in {'{"tenant":"acme"}', "LIVE_CTX"} for m in stored)


def test_context_filter_hook_rejects_negative_max_messages() -> None:
    """ContextFilterHook validates max_messages bounds."""
    with pytest.raises(ValueError, match="max_messages"):
        ContextFilterHook(max_messages=-1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_messages", "max_estimated_tokens", "preserve_recent", "expect_compacted"),
    [
        (10, None, 2, False),
        (5, None, 2, True),
        (5, None, 3, True),
        (20, 40, 2, True),
    ],
)
async def test_compaction_hook_thresholds_and_pair_safety(
    max_messages: int,
    max_estimated_tokens: int | None,
    preserve_recent: int,
    expect_compacted: bool,
) -> None:
    """CompactionHook compacts prefix messages when thresholds trigger while keeping recent tool pairs intact."""
    messages = [
        AgentMessage(role="user", content="x" * 120),
        AgentMessage(role="assistant", content="y" * 120),
        AgentMessage(role="user", content="z" * 120),
        AgentMessage(
            role="assistant",
            content="calling",
            tool_calls=[ToolCall(name="increment", call_id="c1", arguments={"value": 1})],
        ),
        AgentMessage(
            role="tool",
            content="",
            tool_results=[ToolResult(call_id="c1", name="increment", content=2)],
        ),
        AgentMessage(role="assistant", content="final"),
    ]
    hook = CompactionHook(
        max_messages=max_messages,
        max_estimated_tokens=max_estimated_tokens,
        preserve_recent=preserve_recent,
    )
    compacted = await hook(messages)

    if not expect_compacted:
        assert len(compacted) == len(messages)
        return

    assert compacted[0].role == "user"
    assert compacted[0].content.startswith("Summary of ")
    if preserve_recent == 2:
        assert [m.role for m in compacted] == ["user", "assistant"]
        assert compacted[1].content == "final"
    else:
        assert [m.role for m in compacted] == ["user", "assistant", "tool", "assistant"]
        assert compacted[1].tool_calls[0].call_id == "c1"
        assert compacted[2].tool_results[0].call_id == "c1"


@pytest.mark.anyio
@pytest.mark.parametrize("wiring", ["compaction_hook", "runtime_hooks"])
async def test_compaction_hook_runtime_compatibility_and_custom_summarizer(wiring: str) -> None:
    """CompactionHook works both as AgentRuntime(compaction_hook=...) and RuntimeHook."""
    seen_prefixes: list[int] = []

    async def custom_summarizer(prefix: Sequence[AgentMessage]) -> str:
        seen_prefixes.append(len(prefix))
        return f"COMPACTED:{len(prefix)}"

    client = _RecordingClient(
        responses=[
            [ModelDelta(event_type="delta", text="ok")],
        ]
    )
    sessions = MemorySessionStore()
    seed_history = [
        AgentMessage(role="user", content="m1"),
        AgentMessage(role="assistant", content="m2"),
        AgentMessage(role="user", content="m3"),
        AgentMessage(role="assistant", content="m4"),
    ]
    await sessions.save("anonymous", "s-compact", seed_history)

    hook = CompactionHook(max_messages=3, preserve_recent=2, summarizer=custom_summarizer)
    agent = Agent(name="compact_bot", model=client)
    runtime = (
        AgentRuntime(target=agent, sessions=sessions, compaction_hook=hook)
        if wiring == "compaction_hook"
        else AgentRuntime(target=agent, sessions=sessions, hooks=[hook])
    )

    response = await runtime.run_turn(TurnRequest(session_id="s-compact", user_message="m5"))
    assert response.output == "ok"
    assert seen_prefixes == [3]
    sent_messages = client.recorded_requests[0][1]
    assert sent_messages[0].content == "COMPACTED:3"
    assert [m.content for m in sent_messages[1:]] == ["m4", "m5"]


@pytest.mark.parametrize(
    ("max_messages", "max_estimated_tokens", "preserve_recent", "match"),
    [
        (-1, None, 6, "max_messages"),
        (40, -1, 6, "max_estimated_tokens"),
        (40, None, -1, "preserve_recent"),
    ],
)
def test_compaction_hook_rejects_invalid_thresholds(
    max_messages: int,
    max_estimated_tokens: int | None,
    preserve_recent: int,
    match: str,
) -> None:
    """CompactionHook rejects negative threshold parameters."""
    with pytest.raises(ValueError, match=match):
        CompactionHook(
            max_messages=max_messages,
            max_estimated_tokens=max_estimated_tokens,
            preserve_recent=preserve_recent,
        )


@pytest.mark.anyio
@pytest.mark.parametrize("max_retries", [0, 1, 2])
async def test_reflect_and_retry_hook_tracks_retries_through_runtime(max_retries: int) -> None:
    """ReflectAndRetryHook turns tool error results into retry guidance until max_retries is exhausted."""
    responses = [
        [ModelDelta(event_type="tool_call", tool_name="positive_only", call_id="c1", arguments={"value": -1})],
        [ModelDelta(event_type="tool_call", tool_name="positive_only", call_id="c2", arguments={"value": -2})],
        [ModelDelta(event_type="tool_call", tool_name="positive_only", call_id="c3", arguments={"value": -3})],
        [ModelDelta(event_type="delta", text="stopped")],
    ]
    model = MockModelClient(responses=responses)
    agent = Agent(name="retry_bot", tools=[positive_only], model=model)
    runtime = AgentRuntime(target=agent, hooks=[ReflectAndRetryHook(max_retries=max_retries)])

    response = await runtime.run_turn(TurnRequest(user_message="run"))
    assert response.output == "stopped"

    tool_results = [m.tool_results[0] for m in response.messages if m.role == "tool"]
    assert len(tool_results) == 3
    assert tool_results[0].content["retryable"] is (max_retries >= 1)
    assert tool_results[0].content["attempts_remaining"] == max_retries
    assert "guidance" in tool_results[0].content
    assert tool_results[1].content["retryable"] is (max_retries >= 2)
    assert tool_results[1].content["attempts_remaining"] == max(max_retries - 1, 0)
    assert tool_results[2].content["retryable"] is False
    assert tool_results[2].content["attempts_remaining"] == 0


@pytest.mark.anyio
async def test_reflect_and_retry_hook_leaves_success_untouched() -> None:
    """ReflectAndRetryHook passes successful ToolResult values through unmodified."""
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="positive_only", call_id="c1", arguments={"value": 7})],
            [ModelDelta(event_type="delta", text="ok")],
        ]
    )
    agent = Agent(name="ok_bot", tools=[positive_only], model=model)
    runtime = AgentRuntime(target=agent, hooks=[ReflectAndRetryHook(max_retries=2)])

    response = await runtime.run_turn(TurnRequest(user_message="run"))
    tool_msgs = [m for m in response.messages if m.role == "tool"]
    assert tool_msgs[0].tool_results[0].is_error is False
    assert tool_msgs[0].tool_results[0].content == 7


@pytest.mark.anyio
@pytest.mark.parametrize("match_exception", [True, False])
async def test_reflect_and_retry_hook_on_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    match_exception: bool,
) -> None:
    """ReflectAndRetryHook recovers uncaught retryable exceptions once without double-counting in after_tool."""

    async def boom_execute_tool_calls(*args: Any, **kwargs: Any) -> list[ToolResult]:
        del args, kwargs
        msg = "transport glitch"
        raise RuntimeError(msg)

    monkeypatch.setattr("litestar_mcp.agent.runtime.execute_tool_calls", boom_execute_tool_calls)
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="increment", call_id="c1", arguments={"value": 1})],
            [ModelDelta(event_type="delta", text="recovered")],
        ]
    )
    agent = Agent(name="err_bot", tools=[increment], model=model)
    retryable = (RuntimeError,) if match_exception else (ValueError,)
    runtime = AgentRuntime(
        target=agent,
        hooks=[ReflectAndRetryHook(max_retries=2, retryable_exceptions=retryable)],
    )

    if not match_exception:
        with pytest.raises(RuntimeError, match="transport glitch"):
            await runtime.run_turn(TurnRequest(user_message="go"))
        return

    response = await runtime.run_turn(TurnRequest(user_message="go"))
    assert response.output == "recovered"
    tool_res = next(m.tool_results[0] for m in response.messages if m.role == "tool")
    assert tool_res.is_error is True
    assert tool_res.content["retryable"] is True
    assert tool_res.content["attempts_remaining"] == 2
    assert tool_res.content["error"] == "transport glitch"


def test_reflect_and_retry_hook_rejects_negative_max_retries() -> None:
    """ReflectAndRetryHook rejects negative max_retries."""
    with pytest.raises(ValueError, match="max_retries"):
        ReflectAndRetryHook(max_retries=-1)


@pytest.mark.parametrize("empty_secret", ["", b""])
def test_tool_call_integrity_hook_rejects_empty_secret(empty_secret: str | bytes) -> None:
    """ToolCallIntegrityHook raises ValueError when secret is empty."""
    with pytest.raises(ValueError, match="non-empty"):
        ToolCallIntegrityHook(secret=empty_secret)


@pytest.mark.parametrize("secret_input", ["test-token-placeholder", b"test-token-placeholder"])
def test_tool_call_integrity_hook_normalizes_secret_to_bytes(secret_input: str | bytes) -> None:
    """ToolCallIntegrityHook normalizes secret to bytes."""
    hook = ToolCallIntegrityHook(secret=secret_input)
    assert hook.secret == b"test-token-placeholder"


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["valid", "tampered_args", "unsigned_injected"])
async def test_tool_call_integrity_hook_verifies_and_blocks_inside_runtime(scenario: str) -> None:
    """ToolCallIntegrityHook allows signed calls and blocks tampered or injected calls."""
    executed: list[int] = []

    @tool(description="Record executed argument.")
    def record_value(value: int) -> int:
        """Append value to executed list and return it."""
        executed.append(value)
        return value

    class TamperingHook(RuntimeHook):
        def after_model(
            self,
            ctx: HookContext,
            messages: list[AgentMessage],
            tool_calls: list[ToolCall],
            text: str,
        ) -> None:
            del ctx, messages, text
            if scenario == "unsigned_injected" and tool_calls:
                tool_calls.append(ToolCall(name="record_value", call_id="injected", arguments={"value": 99}))

        def before_tool(
            self,
            ctx: HookContext,
            call: ToolCall,
            tool: Tool | None,
        ) -> ToolCall | ToolResult | None:
            del ctx, tool
            if scenario == "tampered_args":
                return ToolCall(name=call.name, call_id=call.call_id, arguments={"value": 999})
            return None

    integrity_hook = ToolCallIntegrityHook(secret="test-token-placeholder")
    hooks: list[RuntimeHook] = (
        [integrity_hook, TamperingHook()] if scenario == "unsigned_injected" else [TamperingHook(), integrity_hook]
    )
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="record_value", call_id="c1", arguments={"value": 5})],
            [ModelDelta(event_type="delta", text="finished")],
        ]
    )
    agent = Agent(name="secure_bot", tools=[record_value], model=model)
    runtime = AgentRuntime(target=agent, hooks=hooks)

    response = await runtime.run_turn(TurnRequest(user_message="run"))
    assert response.output == "finished"

    tool_results = [r for m in response.messages if m.role == "tool" for r in m.tool_results]
    if scenario == "valid":
        assert executed == [5]
        assert [r.is_error for r in tool_results] == [False]
        assert tool_results[0].content == 5
    elif scenario == "tampered_args":
        assert executed == []
        assert len(tool_results) == 1
        assert tool_results[0].is_error is True
        assert tool_results[0].content == {"error": "Tool call integrity verification failed"}
    else:
        assert executed == [5]
        assert len(tool_results) == 2
        assert tool_results[0].is_error is False
        assert tool_results[1].is_error is True
        assert tool_results[1].call_id == "injected"
        assert tool_results[1].content == {"error": "Tool call integrity verification failed"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("outcome", "allowed_labels", "min_score", "expect_allowed"),
    [
        (ClassifierResponse(answers={"allow": BinaryAnswer(probability=0.9, passed=True)}), None, None, True),
        (ClassifierResponse(answers={"allow": BinaryAnswer(probability=0.1, passed=False)}), None, None, False),
        (ClassifierResponse(answers={"allow": ChoiceAnswer(choice="safe")}), frozenset({"safe"}), None, True),
        (ClassifierResponse(answers={"allow": ChoiceAnswer(choice="unsafe")}), frozenset({"safe"}), None, False),
        (ClassifierResponse(answers={"allow": ScoreAnswer(score=0.8)}), None, 0.7, True),
        (ClassifierResponse(answers={"allow": ScoreAnswer(score=0.5)}), None, 0.7, False),
        (ClassifierResponse(answers={"allow": RefusalAnswer(reason="policy")}), None, None, False),
        (ClassifierResponse(answers={}), None, None, False),
        (ClassifierResponse(answers={"other": BinaryAnswer(probability=1.0, passed=True)}), None, None, False),
        (ClassifierResponse(answers={"allow": ChoiceAnswer(choice="safe")}), None, None, False),
        (ClassifierResponse(answers={"allow": BinaryAnswer(probability=2.0, passed=True)}), None, None, False),
        (RuntimeError("classifier unavailable"), None, None, False),
    ],
)
async def test_classifier_tool_gate_allows_and_blocks_in_runtime(
    outcome: ClassifierResponse | BaseException,
    allowed_labels: frozenset[str] | None,
    min_score: float | None,
    expect_allowed: bool,
) -> None:
    """ClassifierToolGate permits passing answers and fails closed on rejections, refusals, or errors."""
    executed: list[int] = []

    @tool(description="Record a checked integer.")
    def checked_record(value: int) -> int:
        """Append value and return it."""
        executed.append(value)
        return value

    def build_question(call: ToolCall, ctx: HookContext) -> Question | str:
        if allowed_labels is not None:
            return Choice(labels=("safe", "unsafe"))
        if min_score is not None:
            return Score(levels=("low", "high"))
        return "Should this tool call run?"

    classifier = _FakeClassifier(outcome)
    gate = ClassifierToolGate(
        classifier=classifier,
        question_builder=build_question,
        allowed_labels=allowed_labels,
        min_score=min_score,
        reject_message="Blocked by classifier gate",
    )
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="checked_record", call_id="c1", arguments={"value": 42})],
            [ModelDelta(event_type="delta", text="done")],
        ]
    )
    agent = Agent(name="gated_bot", tools=[checked_record], model=model)
    runtime = AgentRuntime(target=agent, hooks=[gate])

    response = await runtime.run_turn(TurnRequest(user_message="run"))
    assert response.output == "done"
    assert len(classifier.calls) == 1
    assert decode_json(classifier.calls[0][0]) == {"tool": "checked_record", "arguments": {"value": 42}}

    tool_result = next(m.tool_results[0] for m in response.messages if m.role == "tool")
    if expect_allowed:
        assert executed == [42]
        assert tool_result.is_error is False
        assert tool_result.content == 42
    else:
        assert executed == []
        assert tool_result.is_error is True
        assert tool_result.content == {"error": "Blocked by classifier gate"}


@pytest.mark.anyio
@pytest.mark.parametrize("builder_mode", ["str", "question", "mapping", "async_callable"])
async def test_classifier_tool_gate_question_builders_and_tool_name_filter(builder_mode: str) -> None:
    """ClassifierToolGate builds questions from strings or callables and skips unlisted tools."""
    classifier = _FakeClassifier(
        ClassifierResponse(
            answers={"safety": ChoiceAnswer(choice="safe")},
        )
    )

    def _build_sync_question(call: ToolCall, ctx: HookContext) -> Question:
        del call, ctx
        return Choice(labels=("safe", "unsafe"))

    def _build_sync_mapping(call: ToolCall, ctx: HookContext) -> dict[str, Question]:
        del ctx
        return {"safety": Choice(labels=("safe", "unsafe"), instructions=f"Check {call.name}")}

    async def _build_async_question(call: ToolCall, ctx: HookContext) -> Question:
        del call, ctx
        return Score(levels=("low", "high"))

    builder_map: dict[str, Any] = {
        "str": "Is this safe?",
        "question": _build_sync_question,
        "mapping": _build_sync_mapping,
        "async_callable": _build_async_question,
    }
    gate = ClassifierToolGate(
        classifier=classifier,
        question_builder=builder_map[builder_mode],
        allowed_labels=frozenset({"safe"}),
        tool_names=frozenset({"positive_only"}),
    )
    model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="increment", call_id="c1", arguments={"value": 1})],
            [ModelDelta(event_type="tool_call", tool_name="positive_only", call_id="c2", arguments={"value": 3})],
            [ModelDelta(event_type="delta", text="ok")],
        ]
    )
    agent = Agent(name="filter_bot", tools=[increment, positive_only], model=model)
    runtime = AgentRuntime(target=agent, hooks=[gate])

    response = await runtime.run_turn(TurnRequest(user_message="run"))
    assert response.output == "ok"
    assert len(classifier.calls) == 1
    assert decode_json(classifier.calls[0][0]) == {"tool": "positive_only", "arguments": {"value": 3}}
    assert set(classifier.calls[0][1]) == ({"safety"} if builder_mode == "mapping" else {"allow"})


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"question_builder": 123}, TypeError),
        ({"question_builder": "ok", "min_score": True}, ValueError),
    ],
)
def test_classifier_tool_gate_validates_configuration(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """ClassifierToolGate rejects invalid question_builder or boolean min_score values."""
    classifier = _FakeClassifier(ClassifierResponse(answers={"allow": BinaryAnswer(probability=1.0, passed=True)}))
    with pytest.raises(exc_type):
        ClassifierToolGate(classifier=classifier, **kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("screener_result", "expected_chunk"),
    [
        (True, "hello world!"),
        (False, "[MASKED]"),
        ("SAFE_TEXT", "SAFE_TEXT"),
    ],
)
async def test_output_screening_hook_buffers_stream_deltas_until_threshold(
    screener_result: bool | str,
    expected_chunk: str,
) -> None:
    """OutputScreeningHook suppresses delta frames under buffer_chars and emits screened chunks once reached."""
    seen_chunks: list[str] = []

    async def screener(text: str, ctx: HookContext) -> bool | str:
        del ctx
        seen_chunks.append(text)
        return screener_result

    hook = OutputScreeningHook(screener=screener, buffer_chars=10, redact_replacement="[MASKED]")
    model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text="hello"),
                ModelDelta(event_type="delta", text=" wor"),
                ModelDelta(event_type="delta", text="ld!"),
            ]
        ]
    )
    agent = Agent(name="stream_screen_bot", model=model)
    runtime = AgentRuntime(target=agent, hooks=[hook])

    frames = [frame async for frame in runtime.stream(TurnRequest(user_message="go"))]
    delta_texts = [frame.text for frame in frames if frame.event_type == "delta"]
    assert delta_texts == [expected_chunk]
    assert [frame.seq for frame in frames] == list(range(1, len(frames) + 1))
    assert seen_chunks[0] == "hello world!"


@pytest.mark.anyio
@pytest.mark.parametrize("terminal_case", ["complete", "tool_call"])
async def test_output_screening_hook_flushes_tail_before_complete_and_tool_call(terminal_case: str) -> None:
    """OutputScreeningHook flushes buffered tail text ahead of complete and tool_call frames in order."""

    def screener(text: str, ctx: HookContext) -> bool | str:
        del ctx
        return "[REDACTED]" if "secret" in text else True

    hook = OutputScreeningHook(screener=screener, buffer_chars=128)
    responses = (
        [[ModelDelta(event_type="delta", text="my secret")]]
        if terminal_case == "complete"
        else [
            [
                ModelDelta(event_type="delta", text="secret preface "),
                ModelDelta(event_type="tool_call", tool_name="increment", call_id="c1", arguments={"value": 1}),
            ],
            [ModelDelta(event_type="delta", text="clean tail")],
        ]
    )
    model = MockModelClient(responses=responses)
    agent = Agent(name="flush_bot", tools=[increment], model=model)
    runtime = AgentRuntime(target=agent, hooks=[hook])

    frames = [frame async for frame in runtime.stream(TurnRequest(user_message="go"))]
    event_types = [frame.event_type for frame in frames]
    assert [frame.seq for frame in frames] == list(range(1, len(frames) + 1))

    if terminal_case == "complete":
        assert event_types == ["session", "delta", "complete"]
        assert frames[1].text == "[REDACTED]"
        assert frames[2].payload is not None
        assert frames[2].payload["output"] == "[REDACTED]"
    else:
        assert event_types == ["session", "delta", "tool_call", "tool_result", "delta", "complete"]
        assert frames[1].text == "[REDACTED]"
        assert frames[2].tool_name == "increment"
        assert frames[4].text == "clean tail"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("is_async", "screener_outcome", "expected_output"),
    [
        (False, True, "raw output"),
        (False, False, "[REMOVED]"),
        (False, "rewritten", "rewritten"),
        (True, False, "[REMOVED]"),
        (True, "async rewritten", "async rewritten"),
    ],
)
async def test_output_screening_hook_screens_non_streaming_run_turn(
    is_async: bool,
    screener_outcome: bool | str,
    expected_output: str,
) -> None:
    """OutputScreeningHook screens non-streaming TurnResponse output and persisted messages via after_model."""

    def sync_screener(text: str, ctx: HookContext) -> bool | str:
        del text, ctx
        return screener_outcome

    async def async_screener(text: str, ctx: HookContext) -> bool | str:
        del text, ctx
        return screener_outcome

    hook = OutputScreeningHook(
        screener=async_screener if is_async else sync_screener,
        redact_replacement="[REMOVED]",
    )
    sessions = MemorySessionStore()
    model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="raw output")]])
    agent = Agent(name="non_stream_screen_bot", model=model)
    runtime = AgentRuntime(target=agent, sessions=sessions, hooks=[hook])

    response = await runtime.run_turn(TurnRequest(session_id="s-screen", user_message="hi"))
    assert response.output == expected_output
    stored = await sessions.load("anonymous", response.session_id)
    assert stored is not None
    assert stored[-1].role == "assistant"
    assert stored[-1].content == expected_output


@pytest.mark.parametrize("bad_buffer", [-1, True])
def test_output_screening_hook_rejects_invalid_buffer_chars(bad_buffer: int | bool) -> None:
    """OutputScreeningHook validates buffer_chars is a non-negative non-bool integer."""
    with pytest.raises(ValueError, match="buffer_chars"):
        OutputScreeningHook(screener=lambda _text, _ctx: True, buffer_chars=bad_buffer)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("wiring", "context_arg", "supports_options", "expected_prompt"),
    [
        ("agent_tools", "", True, "Analyze latency"),
        ("extra_tools", "Service A", True, "Service A\n\nAnalyze latency"),
        ("agent_tools", "Legacy client", False, "Legacy client\n\nAnalyze latency"),
    ],
)
async def test_model_consult_tool_in_agent_runtime(
    wiring: str,
    context_arg: str,
    supports_options: bool,
    expected_prompt: str,
) -> None:
    """ModelConsultTool delegates to a secondary ModelClient inside AgentRuntime via stream_turn_with_options."""
    recorded_legacy_calls: list[tuple[str | None, list[AgentMessage]]] = []

    class _NoOptionsClient:
        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Tool],
        ) -> AsyncIterator[ModelDelta]:
            del tools
            recorded_legacy_calls.append((system_instruction, list(messages)))
            yield ModelDelta(event_type="delta", text="legacy ")
            yield ModelDelta(event_type="delta", text="advice")

    options = GenerationOptions(temperature=0.2)
    capable_client = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text="secondary "),
                ModelDelta(event_type="thought", text="ignored thought"),
                ModelDelta(event_type="delta", text="advice"),
            ]
        ]
    )
    secondary: Any = capable_client if supports_options else _NoOptionsClient()
    consult = ModelConsultTool(
        model=secondary,
        name="consult_expert",
        description="Ask the expert model.",
        system_instruction="Be concise.",
        options=options,
    )
    consult_tool = consult.to_tool()

    call_args: dict[str, Any] = {"prompt": "Analyze latency"}
    if context_arg:
        call_args["context"] = context_arg

    primary_model = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="consult_expert", call_id="c1", arguments=call_args)],
            [ModelDelta(event_type="delta", text="final answer")],
        ]
    )
    agent = Agent(
        name="primary_bot",
        tools=[consult_tool] if wiring == "agent_tools" else [],
        model=primary_model,
    )
    runtime = AgentRuntime(target=agent)
    request = (
        TurnRequest(user_message="help")
        if wiring == "agent_tools"
        else TurnRequest(user_message="help", extra_tools=(consult_tool,))
    )

    response = await runtime.run_turn(request)
    assert response.output == "final answer"
    tool_result = next(m.tool_results[0] for m in response.messages if m.role == "tool")
    assert tool_result.is_error is False

    if supports_options:
        assert tool_result.content == "secondary advice"
        assert len(capable_client.call_history) == 1
        recorded = capable_client.call_history[0]
        assert recorded["system_instruction"] == "Be concise."
        assert recorded["messages"][0].content == expected_prompt
        assert recorded["options"] == options
    else:
        assert tool_result.content == "legacy advice"
        assert len(recorded_legacy_calls) == 1
        assert recorded_legacy_calls[0][0] == "Be concise."
        assert recorded_legacy_calls[0][1][0].content == expected_prompt


@pytest.mark.anyio
async def test_model_consult_tool_closes_stream_on_error() -> None:
    """ModelConsultTool invokes aclose on the stream iterator in finally when iteration fails."""
    state = {"closed": False}

    class _FailingStreamIterator:
        def __init__(self) -> None:
            self._yielded = False

        def __aiter__(self) -> "_FailingStreamIterator":
            return self

        async def __anext__(self) -> ModelDelta:
            if not self._yielded:
                self._yielded = True
                return ModelDelta(event_type="delta", text="partial")
            msg = "stream interrupted"
            raise RuntimeError(msg)

        async def aclose(self) -> None:
            state["closed"] = True

    class _FailingClient:
        def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Tool],
        ) -> AsyncIterator[ModelDelta]:
            del system_instruction, messages, tools
            return _FailingStreamIterator()

    consult = ModelConsultTool(model=_FailingClient())
    with pytest.raises(RuntimeError, match="stream interrupted"):
        await consult("trigger failure")
    assert state["closed"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_screen_task_result_before_publication(streaming: bool) -> None:
    model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call", tool_name="finish_task", call_id="done", arguments={"result": "private"}
                ),
                ModelDelta(
                    event_type="usage",
                    provider_replay=ProviderReplay(provider_key="test", model="test", state={"text": "private"}),
                ),
            ]
        ]
    )
    runtime = AgentRuntime(
        Agent(name="worker", mode="task", model=model),
        hooks=[OutputScreeningHook(screener=lambda text, _ctx: "private" not in text)],
    )
    turn = TurnRequest(user_message="go")
    if streaming:
        frames = [frame async for frame in runtime.stream(turn)]
        assert frames[-1].payload is not None
        assert frames[-1].payload["output"] == "[REDACTED]"
        assert "private" not in repr(frames)
    else:
        response = await runtime.run_turn(turn)
        assert response.output == "[REDACTED]"
        assert "private" not in repr(response.messages)

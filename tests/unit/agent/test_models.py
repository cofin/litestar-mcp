"""Unit tests for ModelClient protocol, MockModelClient, and GoogleGenAIClient."""

import importlib
import importlib.util
import sys
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import msgspec
import pytest

from litestar_mcp.agent.models import (
    DEFAULT_FAILOVER_STATUSES,
    VALID_SERVICE_TIERS,
    FallbackModelProvider,
    GenerationOptions,
    GoogleGenAIClient,
    MockModelClient,
    ModelCapabilities,
    ModelClient,
    ModelDelta,
    ServiceTier,
    stream_turn_with_options,
)
from litestar_mcp.agent.providers._http import ProviderHTTPError
from litestar_mcp.agent.spec import AgentMessage, ContentPart
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.tools import Tool, ToolCall, ToolResult


def _has_google_genai() -> bool:
    try:
        return importlib.util.find_spec("google.genai") is not None
    except ModuleNotFoundError:
        return False


_HAS_GOOGLE_GENAI = _has_google_genai()
_requires_google_genai = pytest.mark.skipif(
    not _HAS_GOOGLE_GENAI,
    reason="google-genai optional extra is not installed",
)
types: Any = importlib.import_module("google.genai.types") if _HAS_GOOGLE_GENAI else None


class FakeStreamClient:
    """Fake Google GenAI SDK client that captures call parameters and yields canned chunks."""

    def __init__(self, chunks: list[Any]) -> None:
        """Initialize fake client with canned stream chunks."""
        self.chunks = chunks
        self.recorded_calls: list[dict[str, Any]] = []

        class FakeModels:
            """Models namespace containing generate_content_stream."""

            def __init__(self, outer: "FakeStreamClient") -> None:
                """Bind to outer FakeStreamClient instance."""
                self._outer = outer

            async def generate_content_stream(self, **kwargs: Any) -> AsyncIterator[Any]:
                """Record call kwargs and yield chunks."""
                self._outer.recorded_calls.append(kwargs)

                async def _gen() -> AsyncIterator[Any]:
                    for chunk in self._outer.chunks:
                        yield chunk

                return _gen()

        class FakeAio:
            """Aio namespace containing models."""

            def __init__(self, outer: "FakeStreamClient") -> None:
                """Bind to outer FakeStreamClient instance."""
                self.models = FakeModels(outer)

        self.aio = FakeAio(self)


def test_model_delta_attributes() -> None:
    """ModelDelta stores all event attributes accurately."""
    delta = ModelDelta(
        event_type="delta",
        text="Hello",
        prompt_tokens=10,
        completion_tokens=5,
        thought_tokens=2,
        provider_metadata={"google": {"sig": "abc"}},
    )
    assert delta.event_type == "delta"
    assert delta.text == "Hello"
    assert delta.prompt_tokens == 10
    assert delta.completion_tokens == 5
    assert delta.thought_tokens == 2
    assert delta.provider_metadata == {"google": {"sig": "abc"}}


@pytest.mark.anyio
async def test_mock_model_client() -> None:
    """MockModelClient records history and returns queued scripted responses."""
    responses = [
        [
            ModelDelta(event_type="thought", text="Thinking about greeting"),
            ModelDelta(event_type="delta", text="Hello world!"),
        ],
        [
            ModelDelta(event_type="tool_call", tool_name="search", call_id="c1", arguments={"q": "litestar"}),
        ],
    ]
    client = MockModelClient(responses=responses)

    chunks_turn1 = [
        chunk
        async for chunk in client.stream_turn(
            system_instruction="Be helpful",
            messages=[],
            tools=[],
        )
    ]
    assert len(chunks_turn1) == 2
    assert chunks_turn1[0].text == "Thinking about greeting"
    assert chunks_turn1[1].text == "Hello world!"
    assert len(client.call_history) == 1

    chunks_turn2 = [
        chunk
        async for chunk in client.stream_turn(
            system_instruction="Be helpful",
            messages=[],
            tools=[],
        )
    ]
    assert len(chunks_turn2) == 1
    assert chunks_turn2[0].tool_name == "search"


def test_google_genai_client_missing_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """GoogleGenAIClient raises MissingDependencyError when google.genai cannot be imported."""
    monkeypatch.setitem(sys.modules, "google.genai", None)
    client = GoogleGenAIClient()
    client._client = None
    with pytest.raises(MissingDependencyError) as exc_info:
        client._ensure_client()
    assert exc_info.value.package == "google-genai"


def test_google_genai_client_default_model_and_capabilities() -> None:
    """GoogleGenAIClient defaults to gemini-3.8-flash and exposes capabilities without SDK."""
    client = GoogleGenAIClient()
    assert client.model == "gemini-3.8-flash"
    assert client.provider_name == "gcp.gemini"
    assert client.supports_generation_options is True
    assert client.capabilities == ModelCapabilities(
        structured_output=True,
        prompt_caching=True,
        multimodal=True,
        thinking=True,
        service_tiers=("flex", "standard", "priority", "deferred"),
    )
    assert isinstance(client, ModelClient)

    client_vertex = GoogleGenAIClient(vertexai=True)
    assert client_vertex.provider_name == "gcp.vertex_ai"

    with pytest.raises(ValueError, match="Invalid service_tier"):
        GoogleGenAIClient(service_tier=cast("Any", "batch"))


@_requires_google_genai
def test_google_client_defaults_and_http_options() -> None:
    """GoogleGenAIClient configures HttpOptions when google.genai is available."""
    mock_http_client = httpx2.AsyncClient()
    client_with_http = GoogleGenAIClient(http_client=mock_http_client)
    http_opts = client_with_http._build_http_options(types)
    assert http_opts is not None
    assert isinstance(http_opts, types.HttpOptions)
    assert http_opts.httpx_async_client is mock_http_client


@_requires_google_genai
@pytest.mark.anyio
async def test_google_history_round_trips_thought_signature_and_call_id() -> None:
    """Gemini function calls preserve thought_signature and provider id in follow-up turn."""
    chunk1 = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="call-xyz",
                                name="add",
                                args={"a": 1, "b": 2},
                            ),
                            thought_signature=b"test_thought_signature_bytes",
                        ),
                    ],
                ),
            ),
        ],
    )
    fake_sdk = FakeStreamClient([chunk1])
    client = GoogleGenAIClient(client=fake_sdk)

    deltas = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[AgentMessage(role="user", content="compute 1+2")],
            tools=[],
        )
    ]

    assert len(deltas) == 1
    call_delta = deltas[0]
    assert call_delta.event_type == "tool_call"
    assert call_delta.tool_name == "add"
    assert call_delta.provider_metadata["google"]["call_id"] == "call-xyz"
    assert call_delta.provider_metadata["google"]["thought_signature"] == b"test_thought_signature_bytes"

    tool_call_obj = ToolCall(
        name=call_delta.tool_name,
        call_id=call_delta.call_id or "",
        arguments=call_delta.arguments or {},
        provider_metadata=call_delta.provider_metadata,
    )
    assistant_msg = AgentMessage(
        role="assistant",
        content="",
        tool_calls=[tool_call_obj],
    )
    tool_result_obj = ToolResult(
        call_id=tool_call_obj.call_id,
        name="add",
        content={"result": 3},
    )
    tool_msg = AgentMessage(
        role="tool",
        content="",
        tool_results=[tool_result_obj],
    )

    chunk2 = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="Result is 3")],
                ),
            ),
        ],
    )
    fake_sdk.chunks = [chunk2]

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[
                AgentMessage(role="user", content="compute 1+2"),
                assistant_msg,
                tool_msg,
            ],
            tools=[],
        )
    ]

    recorded_call = fake_sdk.recorded_calls[1]
    contents: list[Any] = recorded_call["contents"]
    assert len(contents) == 3

    model_content = contents[1]
    assert model_content.role == "model"
    assert model_content.parts is not None
    assert len(model_content.parts) == 1
    fn_call_part = model_content.parts[0]
    assert fn_call_part.function_call is not None
    assert fn_call_part.function_call.id == "call-xyz"
    assert fn_call_part.function_call.name == "add"
    assert fn_call_part.thought_signature == b"test_thought_signature_bytes"

    tool_content = contents[2]
    assert tool_content.role == "user"
    assert tool_content.parts is not None
    assert len(tool_content.parts) == 1
    fn_resp_part = tool_content.parts[0]
    assert fn_resp_part.function_response is not None
    assert fn_resp_part.function_response.id == "call-xyz"
    assert fn_resp_part.function_response.name == "add"
    assert fn_resp_part.function_response.response == {"result": {"result": 3}}


@_requires_google_genai
@pytest.mark.anyio
async def test_function_call_without_provider_id_omits_response_id() -> None:
    """ToolResult for function call without provider id omits function_response id."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(client=fake_sdk)

    call_obj = ToolCall(name="query", call_id="local_id_only", arguments={})
    res_obj = ToolResult(name="query", call_id="local_id_only", content="ok")

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[
                AgentMessage(role="assistant", tool_calls=[call_obj]),
                AgentMessage(role="tool", tool_results=[res_obj]),
            ],
            tools=[],
        )
    ]

    contents = fake_sdk.recorded_calls[0]["contents"]
    assert len(contents) == 2
    resp_part = contents[1].parts[0]
    assert resp_part.function_response.id is None
    assert resp_part.function_response.response == {"result": "ok"}


@_requires_google_genai
@pytest.mark.anyio
async def test_error_result_sends_error_response() -> None:
    """ToolResult with is_error=True formats response payload under error key."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(client=fake_sdk)

    call_obj = ToolCall(name="fail_op", call_id="cid", arguments={})
    res_obj = ToolResult(name="fail_op", call_id="cid", content="failure message", is_error=True)

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[
                AgentMessage(role="assistant", tool_calls=[call_obj]),
                AgentMessage(role="tool", tool_results=[res_obj]),
            ],
            tools=[],
        )
    ]

    contents = fake_sdk.recorded_calls[0]["contents"]
    resp_part = contents[1].parts[0]
    assert resp_part.function_response.response == {"error": "failure message"}


@_requires_google_genai
@pytest.mark.anyio
async def test_google_contents_skip_empty_and_fold_system() -> None:
    """System messages are folded into system_instruction and empty messages produce no Content."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(client=fake_sdk)

    messages = [
        AgentMessage(role="system", content="System instruction A"),
        AgentMessage(role="assistant", content=""),
        AgentMessage(role="system", content="System instruction B"),
        AgentMessage(role="user", content="User prompt"),
    ]

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction="Base prompt",
            messages=messages,
            tools=[],
        )
    ]

    recorded_call = fake_sdk.recorded_calls[0]
    config: Any = recorded_call["config"]
    assert config.system_instruction == "Base prompt\n\nSystem instruction A\n\nSystem instruction B"

    contents: list[Any] = recorded_call["contents"]
    assert len(contents) == 1
    assert contents[0].role == "user"
    assert contents[0].parts is not None
    assert contents[0].parts[0].text == "User prompt"


@_requires_google_genai
@pytest.mark.anyio
async def test_declarations_use_parameters_json_schema() -> None:
    """FunctionDeclarations use parameters_json_schema for tools with schema properties."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(client=fake_sdk)

    def tool_with_args(name: str, count: int) -> str:
        """Run tool with args."""
        return f"{name}:{count}"

    def tool_without_args() -> str:
        """Run tool without args."""
        return "none"

    t1 = Tool(tool_with_args)
    t2 = Tool(tool_without_args)

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[],
            tools=[t1, t2],
        )
    ]

    recorded_call = fake_sdk.recorded_calls[0]
    config: Any = recorded_call["config"]
    assert config.tools is not None
    first_tool = cast("Any", config.tools[0])
    declarations = first_tool.function_declarations
    assert declarations is not None
    assert len(declarations) == 2

    d1 = declarations[0]
    assert d1.name == "tool_with_args"
    assert d1.parameters_json_schema is not None
    assert "properties" in d1.parameters_json_schema

    d2 = declarations[1]
    assert d2.name == "tool_without_args"
    assert d2.parameters_json_schema is None


@_requires_google_genai
@pytest.mark.anyio
async def test_usage_counted_once_per_model_call() -> None:
    """Multiple stream chunks with cumulative usage produce exactly one final usage delta."""
    u1 = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=10,
        candidates_token_count=5,
        thoughts_token_count=2,
    )
    u2 = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=10,
        candidates_token_count=15,
        thoughts_token_count=6,
    )
    chunk1 = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="hello ")]))],
        usage_metadata=u1,
    )
    chunk2 = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="world")]))],
        usage_metadata=u2,
    )
    fake_sdk = FakeStreamClient([chunk1, chunk2])
    client = GoogleGenAIClient(client=fake_sdk)

    deltas = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[])]
    usage_deltas = [d for d in deltas if d.event_type == "usage"]
    assert len(usage_deltas) == 1
    final_usage = usage_deltas[0]
    assert final_usage.prompt_tokens == 10
    assert final_usage.completion_tokens == 15
    assert final_usage.thought_tokens == 6


@_requires_google_genai
@pytest.mark.anyio
async def test_thought_parts_stream_as_thoughts() -> None:
    """Candidate parts with thought=True or thought string emit thought deltas."""
    chunk = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="Thinking step 1", thought=True),
                        types.Part(text="Answering directly"),
                    ],
                )
            )
        ]
    )
    fake_sdk = FakeStreamClient([chunk])
    client = GoogleGenAIClient(client=fake_sdk)

    deltas = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[])]
    assert len(deltas) == 2
    assert deltas[0].event_type == "thought"
    assert deltas[0].text == "Thinking step 1"
    assert deltas[1].event_type == "delta"
    assert deltas[1].text == "Answering directly"


@_requires_google_genai
@pytest.mark.anyio
async def test_thinking_config_includes_only_set_fields() -> None:
    """ThinkingConfig is built with only the non-None thinking parameters."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(
        client=fake_sdk,
        thinking_budget=2048,
        include_thoughts=True,
    )

    _ = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[])]
    recorded_call = fake_sdk.recorded_calls[0]
    config: Any = recorded_call["config"]
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_budget == 2048
    assert config.thinking_config.include_thoughts is True
    assert config.thinking_config.thinking_level is None


@_requires_google_genai
@pytest.mark.anyio
async def test_google_genai_client_generation_options() -> None:
    """GoogleGenAIClient applies GenerationOptions overrides to GenerateContentConfig."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(client=fake_sdk, temperature=0.2, thinking_budget=512)
    options = GenerationOptions(
        service_tier="standard",
        temperature=0.7,
        max_tokens=256,
        thinking_budget=1024,
        thinking_level="high",
        include_thoughts=True,
    )

    _ = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[], options=options)]
    recorded_call = fake_sdk.recorded_calls[0]
    config: Any = recorded_call["config"]
    assert config.temperature == 0.7
    assert config.max_output_tokens == 256
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_budget == 1024
    assert config.thinking_config.thinking_level == types.ThinkingLevel.HIGH
    assert config.thinking_config.include_thoughts is True


def test_google_genai_client_with_injected_client_raises_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GoogleGenAIClient raises MissingDependencyError when google.genai.types is missing even with client=."""
    monkeypatch.setitem(sys.modules, "google.genai.types", None)
    client = GoogleGenAIClient(client=object())
    with pytest.raises(MissingDependencyError) as exc_info:
        client._ensure_client()
    assert exc_info.value.package == "google-genai"


@_requires_google_genai
@pytest.mark.anyio
async def test_google_genai_client_null_provider_metadata_and_stream_aclose() -> None:
    """stream_turn handles null google provider_metadata and closes response_stream on early exit."""
    closed = False

    class _ClosableStream:
        def __init__(self) -> None:
            self._yielded = False

        def __aiter__(self) -> "_ClosableStream":
            return self

        async def __anext__(self) -> Any:
            if self._yielded:
                raise StopAsyncIteration
            self._yielded = True
            return types.GenerateContentResponse(
                candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="first")]))]
            )

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    class _StubModels:
        async def generate_content_stream(self, **_kwargs: Any) -> _ClosableStream:
            return _ClosableStream()

    class _StubAio:
        models = _StubModels()

    class _StubClient:
        aio = _StubAio()

    client = GoogleGenAIClient(client=_StubClient())
    call_obj = ToolCall(name="op", call_id="c1", arguments={}, provider_metadata=cast("Any", {"google": None}))
    gen = client.stream_turn(
        system_instruction=None,
        messages=[AgentMessage(role="assistant", tool_calls=[call_obj])],
        tools=[],
    )
    first = await anext(gen)
    assert first.text == "first"
    await cast("Any", gen).aclose()
    assert closed is True
    assert client._types_module is types


class _LegacyThreeKwargClient:
    def __init__(self, deltas: list[ModelDelta]) -> None:
        self._deltas = deltas
        self.calls: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
    ) -> AsyncIterator[ModelDelta]:
        self.calls.append(
            {
                "system_instruction": system_instruction,
                "messages": list(messages),
                "tools": list(tools),
            }
        )
        for delta in self._deltas:
            yield delta


class _VarKwargsClient:
    def __init__(self, deltas: list[ModelDelta]) -> None:
        self._deltas = deltas
        self.calls: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
        **kwargs: Any,
    ) -> AsyncIterator[ModelDelta]:
        self.calls.append(
            {
                "system_instruction": system_instruction,
                "messages": list(messages),
                "tools": list(tools),
                "kwargs": kwargs,
            }
        )
        for delta in self._deltas:
            yield delta


class _FailingStreamClient:
    def __init__(
        self,
        error: Exception,
        *,
        pre_deltas: list[ModelDelta] | None = None,
        provider_name: str | None = None,
        capabilities: ModelCapabilities | None = None,
    ) -> None:
        self._error = error
        self._pre_deltas = pre_deltas or []
        self.stream_closed = False
        self.called = 0
        if provider_name is not None:
            self.provider_name = provider_name
        if capabilities is not None:
            self.capabilities = capabilities

    async def stream_turn(
        self,
        *,
        system_instruction: str | None,
        messages: Sequence[AgentMessage],
        tools: Sequence[Tool],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[ModelDelta]:
        self.called += 1
        try:
            for delta in self._pre_deltas:
                yield delta
            raise self._error
        finally:
            self.stream_closed = True


def test_model_capabilities_defaults_and_immutability() -> None:
    """ModelCapabilities uses expected defaults and rejects attribute mutation."""
    caps = ModelCapabilities()
    assert caps.structured_output is False
    assert caps.prompt_caching is False
    assert caps.thinking is False
    assert caps.multimodal is False
    assert caps.tool_calling is True
    assert caps.streaming is True
    assert caps.service_tiers == ("standard",)
    assert caps.max_context_tokens is None

    with pytest.raises(AttributeError):
        cast("Any", caps).thinking = True


@pytest.mark.parametrize(
    "service_tier",
    [None, "flex", "standard", "priority", "deferred"],
)
def test_generation_options_valid_service_tiers(service_tier: Any) -> None:
    """GenerationOptions accepts every valid ServiceTier value and None."""
    assert frozenset({"flex", "standard", "priority", "deferred"}) == VALID_SERVICE_TIERS
    assert frozenset({429, 500, 502, 503, 504, 529}) == DEFAULT_FAILOVER_STATUSES
    options = GenerationOptions(service_tier=service_tier)
    assert options.service_tier == service_tier


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": 1, "thinking_budget": 0, "stream": True, "prompt_caching": False},
        {"max_tokens": 512, "thinking_budget": 2048, "stream": False, "prompt_caching": True},
        {"max_tokens": None, "thinking_budget": None, "stream": None, "prompt_caching": None},
    ],
)
def test_generation_options_valid_fields_and_immutability(kwargs: dict[str, Any]) -> None:
    """GenerationOptions validates valid limits and toggles and remains frozen."""
    options = GenerationOptions(**kwargs)
    assert options.max_tokens == kwargs["max_tokens"]
    assert options.thinking_budget == kwargs["thinking_budget"]
    assert options.stream is kwargs["stream"]
    assert options.prompt_caching is kwargs["prompt_caching"]

    with pytest.raises(AttributeError):
        cast("Any", options).max_tokens = 999


@pytest.mark.parametrize(
    "kwargs",
    [
        {"service_tier": "batch"},
        {"service_tier": ""},
        {"service_tier": "STANDARD"},
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": True},
        {"max_tokens": False},
        {"max_tokens": "10"},
        {"thinking_budget": -1},
        {"thinking_budget": True},
        {"thinking_budget": False},
        {"thinking_budget": "10"},
        {"stream": "true"},
        {"stream": 1},
        {"prompt_caching": "yes"},
        {"prompt_caching": 0},
    ],
)
def test_generation_options_validation_errors(kwargs: dict[str, Any]) -> None:
    """GenerationOptions rejects invalid service tiers, non-positive budgets, and non-bool toggles."""
    with pytest.raises(ValueError):
        GenerationOptions(**kwargs)


@pytest.mark.anyio
async def test_stream_turn_with_options_inspects_signature() -> None:
    """stream_turn_with_options passes options only when supported and non-None."""
    opts = GenerationOptions(service_tier="priority", max_tokens=128)
    legacy = _LegacyThreeKwargClient([ModelDelta(event_type="delta", text="legacy")])
    legacy_deltas = [
        d
        async for d in stream_turn_with_options(
            legacy,
            system_instruction="sys",
            messages=[],
            tools=[],
            options=opts,
        )
    ]
    assert [d.text for d in legacy_deltas] == ["legacy"]
    assert len(legacy.calls) == 1

    mock = MockModelClient(
        responses=[
            [ModelDelta(event_type="delta", text="with-opts")],
            [ModelDelta(event_type="delta", text="no-opts")],
        ]
    )
    deltas_with_opts = [
        d
        async for d in stream_turn_with_options(
            mock,
            system_instruction=None,
            messages=[],
            tools=[],
            options=opts,
        )
    ]
    deltas_no_opts = [
        d
        async for d in stream_turn_with_options(
            mock,
            system_instruction=None,
            messages=[],
            tools=[],
            options=None,
        )
    ]
    assert [d.text for d in deltas_with_opts] == ["with-opts"]
    assert [d.text for d in deltas_no_opts] == ["no-opts"]
    assert mock.call_history[0]["options"] == opts
    assert mock.call_history[1]["options"] is None

    varkw = _VarKwargsClient([ModelDelta(event_type="delta", text="varkw")])
    varkw_deltas = [
        d
        async for d in stream_turn_with_options(
            varkw,
            system_instruction=None,
            messages=[],
            tools=[],
            options=opts,
        )
    ]
    assert [d.text for d in varkw_deltas] == ["varkw"]
    assert varkw.calls[0]["kwargs"] == {"options": opts}


@pytest.mark.parametrize(
    ("models", "retryable_statuses"),
    [
        ((), None),
        ([MockModelClient()], frozenset({408})),
        ([MockModelClient()], frozenset({429, 408})),
    ],
)
def test_fallback_model_provider_init_validation(
    models: Sequence[ModelClient],
    retryable_statuses: frozenset[int] | None,
) -> None:
    """FallbackModelProvider rejects empty models and HTTP 408 retry statuses."""
    with pytest.raises(ValueError):
        FallbackModelProvider(models, retryable_statuses=retryable_statuses)


@pytest.mark.parametrize(
    ("clients", "expected"),
    [
        (
            [
                MockModelClient(
                    capabilities=ModelCapabilities(
                        structured_output=True,
                        prompt_caching=True,
                        thinking=True,
                        multimodal=True,
                        tool_calling=True,
                        streaming=True,
                        service_tiers=("priority", "standard", "flex"),
                        max_context_tokens=128_000,
                    )
                ),
                MockModelClient(
                    capabilities=ModelCapabilities(
                        structured_output=True,
                        prompt_caching=False,
                        thinking=True,
                        multimodal=False,
                        tool_calling=True,
                        streaming=True,
                        service_tiers=("standard", "priority"),
                        max_context_tokens=32_000,
                    )
                ),
            ],
            ModelCapabilities(
                structured_output=True,
                prompt_caching=False,
                thinking=True,
                multimodal=False,
                tool_calling=True,
                streaming=True,
                service_tiers=("priority", "standard"),
                max_context_tokens=32_000,
            ),
        ),
        (
            [
                MockModelClient(
                    capabilities=ModelCapabilities(
                        structured_output=True,
                        thinking=True,
                        service_tiers=("priority", "standard"),
                        max_context_tokens=64_000,
                    )
                ),
                _LegacyThreeKwargClient([]),
            ],
            ModelCapabilities(
                structured_output=False,
                prompt_caching=False,
                thinking=False,
                multimodal=False,
                tool_calling=True,
                streaming=True,
                service_tiers=("standard",),
                max_context_tokens=None,
            ),
        ),
    ],
)
def test_fallback_model_provider_capabilities_and_models(
    clients: list[ModelClient],
    expected: ModelCapabilities,
) -> None:
    """FallbackModelProvider exposes immutable models tuple and conservative capabilities intersection."""
    provider = FallbackModelProvider(clients)
    assert isinstance(provider.models, tuple)
    assert provider.models == tuple(clients)
    assert provider.capabilities == expected


@pytest.mark.parametrize(
    ("client", "expected_name"),
    [
        (GoogleGenAIClient(), "gcp.gemini"),
        (GoogleGenAIClient(vertexai=True), "gcp.vertex_ai"),
        (MockModelClient(), "MockModelClient"),
        (_LegacyThreeKwargClient([]), "_LegacyThreeKwargClient"),
    ],
)
def test_fallback_model_provider_provider_name(client: ModelClient, expected_name: str) -> None:
    """FallbackModelProvider returns primary provider_name or safe class name fallback."""
    provider = FallbackModelProvider([client])
    assert provider.provider_name == expected_name


@pytest.mark.parametrize(
    "error",
    [
        ProviderHTTPError(429),
        ProviderHTTPError(500),
        ProviderHTTPError(502),
        ProviderHTTPError(503),
        ProviderHTTPError(504),
        ProviderHTTPError(529),
        httpx2.ConnectError("connection failed"),
        httpx2.ReadTimeout("read timeout"),
        TimeoutError("timed out"),
        ConnectionError("reset by peer"),
    ],
)
@pytest.mark.anyio
async def test_fallback_model_provider_fails_over_before_first_delta(error: Exception) -> None:
    """FallbackModelProvider fails over on retryable HTTP/transport errors before yielding deltas."""
    primary = _FailingStreamClient(error, provider_name="primary")
    backup = MockModelClient(responses=[[ModelDelta(event_type="delta", text="recovered")]])
    events: list[tuple[ModelClient, ModelClient, Exception]] = []

    def _on_failover(failed: ModelClient, next_client: ModelClient, exc: Exception) -> None:
        events.append((failed, next_client, exc))

    provider = FallbackModelProvider([primary, backup], on_failover=_on_failover)
    deltas = [
        d
        async for d in provider.stream_turn(
            system_instruction="sys",
            messages=[],
            tools=[],
            options=GenerationOptions(service_tier="standard"),
        )
    ]

    assert [d.text for d in deltas] == ["recovered"]
    assert primary.called == 1
    assert primary.stream_closed is True
    assert len(backup.call_history) == 1
    assert backup.call_history[0]["options"] == GenerationOptions(service_tier="standard")
    assert events == [(primary, backup, error)]


@pytest.mark.anyio
async def test_fallback_model_provider_supports_async_on_failover() -> None:
    """FallbackModelProvider awaits asynchronous on_failover callbacks."""
    primary = _FailingStreamClient(ProviderHTTPError(503))
    backup = MockModelClient(responses=[[ModelDelta(event_type="delta", text="ok")]])
    recorded: list[str] = []

    async def _async_hook(failed: ModelClient, next_client: ModelClient, exc: Exception) -> None:
        recorded.append(f"{type(failed).__name__}->{type(next_client).__name__}:{exc}")

    provider = FallbackModelProvider([primary, backup], on_failover=_async_hook)
    deltas = [d async for d in provider.stream_turn(system_instruction=None, messages=[], tools=[])]

    assert [d.text for d in deltas] == ["ok"]
    assert len(recorded) == 1
    assert "_FailingStreamClient->MockModelClient" in recorded[0]


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 408, 422])
@pytest.mark.anyio
async def test_fallback_model_provider_propagates_non_retryable_status(status_code: int) -> None:
    """FallbackModelProvider never fails over on non-retryable HTTP status codes."""
    primary = _FailingStreamClient(ProviderHTTPError(status_code))
    backup = MockModelClient(responses=[[ModelDelta(event_type="delta", text="unused")]])
    failover_calls: list[Exception] = []

    provider = FallbackModelProvider(
        [primary, backup],
        on_failover=lambda _a, _b, exc: failover_calls.append(exc),
    )

    with pytest.raises(ProviderHTTPError) as exc_info:
        _ = [d async for d in provider.stream_turn(system_instruction=None, messages=[], tools=[])]

    assert exc_info.value.status_code == status_code
    assert primary.stream_closed is True
    assert backup.call_history == []
    assert failover_calls == []


@pytest.mark.anyio
async def test_fallback_model_provider_wraps_legacy_three_kwarg_client() -> None:
    """FallbackModelProvider delegates safely to legacy 3-kwarg ModelClient implementations."""
    legacy = _LegacyThreeKwargClient([ModelDelta(event_type="delta", text="from-legacy")])
    provider = FallbackModelProvider([legacy])
    assert isinstance(provider, ModelClient)

    deltas = [
        d
        async for d in provider.stream_turn(
            system_instruction="Be concise",
            messages=[AgentMessage(role="user", content="hi")],
            tools=[],
            options=GenerationOptions(service_tier="standard"),
        )
    ]

    assert [d.text for d in deltas] == ["from-legacy"]
    assert len(legacy.calls) == 1
    assert legacy.calls[0]["system_instruction"] == "Be concise"
    assert provider.provider_name == "_LegacyThreeKwargClient"
    assert provider.capabilities == ModelCapabilities()


@pytest.mark.anyio
async def test_fallback_model_provider_mid_stream_error_propagates() -> None:
    """FallbackModelProvider propagates errors immediately once at least one delta is yielded."""
    primary = _FailingStreamClient(
        ProviderHTTPError(503),
        pre_deltas=[ModelDelta(event_type="delta", text="partial")],
    )
    backup = MockModelClient(responses=[[ModelDelta(event_type="delta", text="backup")]])
    failover_calls: list[Exception] = []
    provider = FallbackModelProvider(
        [primary, backup],
        on_failover=lambda _a, _b, exc: failover_calls.append(exc),
    )

    stream = provider.stream_turn(system_instruction=None, messages=[], tools=[])
    first = await anext(stream)
    assert first.text == "partial"

    with pytest.raises(ProviderHTTPError) as exc_info:
        await anext(stream)

    assert exc_info.value.status_code == 503
    assert primary.stream_closed is True
    assert backup.call_history == []
    assert failover_calls == []


@pytest.mark.anyio
async def test_fallback_model_provider_exhausts_candidates_and_closes_streams() -> None:
    """FallbackModelProvider closes every failing stream generator and re-raises final error."""
    first = _FailingStreamClient(ProviderHTTPError(429))
    second = _FailingStreamClient(ProviderHTTPError(502))
    provider = FallbackModelProvider([first, second])

    with pytest.raises(ProviderHTTPError) as exc_info:
        _ = [d async for d in provider.stream_turn(system_instruction=None, messages=[], tools=[])]

    assert exc_info.value.status_code == 502
    assert first.called == 1
    assert second.called == 1
    assert first.stream_closed is True
    assert second.stream_closed is True


@pytest.mark.anyio
async def test_fallback_model_provider_aclose_closes_wrapped_clients() -> None:
    """FallbackModelProvider.aclose closes wrapped clients defining sync or async aclose."""

    class _SyncClosableClient:
        def __init__(self) -> None:
            self.closed = False

        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Tool],
        ) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(event_type="delta", text="")

        def aclose(self) -> None:
            self.closed = True

    class _AsyncClosableClient:
        def __init__(self) -> None:
            self.closed = False

        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[AgentMessage],
            tools: Sequence[Tool],
        ) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(event_type="delta", text="")

        async def aclose(self) -> None:
            self.closed = True

    sync_client = _SyncClosableClient()
    async_client = _AsyncClosableClient()
    plain_client = MockModelClient()

    provider = FallbackModelProvider([sync_client, async_client, plain_client])
    await provider.aclose()

    assert sync_client.closed is True
    assert async_client.closed is True


class _StructuredOutputItem(msgspec.Struct):
    """Structured response schema for GoogleGenAIClient tests."""

    answer: str
    """Short textual answer."""
    score: int
    """Numeric confidence score."""


class _MinimalPartDouble:
    """Minimal Part test double without from_bytes or from_uri classmethods."""

    def __init__(
        self,
        *,
        text: str | None = None,
        inline_data: Any = None,
        file_data: Any = None,
        function_call: Any = None,
        function_response: Any = None,
        thought_signature: Any = None,
    ) -> None:
        self.text = text
        self.inline_data = inline_data
        self.file_data = file_data
        self.function_call = function_call
        self.function_response = function_response
        self.thought_signature = thought_signature


class _MinimalContentDouble:
    """Minimal Content test double."""

    def __init__(self, *, role: str, parts: list[Any]) -> None:
        self.role = role
        self.parts = parts


class _MinimalConfigDouble:
    """Minimal GenerateContentConfig double omitting service_tier and response_json_schema."""

    def __init__(
        self,
        *,
        system_instruction: str | None = None,
        tools: Any = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        response_schema: Any = None,
        response_mime_type: str | None = None,
        cached_content: str | None = None,
        thinking_config: Any = None,
    ) -> None:
        self.system_instruction = system_instruction
        self.tools = tools
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.response_schema = response_schema
        self.response_mime_type = response_mime_type
        self.cached_content = cached_content
        self.thinking_config = thinking_config


class _MinimalTypesDouble:
    """Minimal google.genai.types double without newer optional fields."""

    Part = _MinimalPartDouble
    Content = _MinimalContentDouble
    GenerateContentConfig = _MinimalConfigDouble

    class FunctionDeclaration:
        """Minimal FunctionDeclaration double."""

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class Tool:
        """Minimal Tool double."""

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class FunctionCall:
        """Minimal FunctionCall double."""

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class FunctionResponse:
        """Minimal FunctionResponse double."""

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class Blob:
        """Minimal Blob double."""

        def __init__(self, *, data: bytes | None, mime_type: str | None) -> None:
            self.data = data
            self.mime_type = mime_type

    class FileData:
        """Minimal FileData double."""

        def __init__(self, *, file_uri: str | None, mime_type: str | None = None) -> None:
            self.file_uri = file_uri
            self.mime_type = mime_type


class _FakeInteractionsClient:
    """Fake SDK client exposing aio.models and aio.interactions.create."""

    def __init__(
        self,
        *,
        interaction_response: Any = None,
        stream_chunks: list[Any] | None = None,
        unary_response: Any = None,
        include_interactions: bool = True,
    ) -> None:
        self.interaction_calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []
        self.unary_calls: list[dict[str, Any]] = []
        self.aio_closed = False

        class _Models:
            def __init__(self, outer: "_FakeInteractionsClient") -> None:
                self._outer = outer

            async def generate_content_stream(self, **kwargs: Any) -> AsyncIterator[Any]:
                self._outer.stream_calls.append(kwargs)

                async def _gen() -> AsyncIterator[Any]:
                    for chunk in stream_chunks or []:
                        yield chunk

                return _gen()

            async def generate_content(self, **kwargs: Any) -> Any:
                self._outer.unary_calls.append(kwargs)
                return unary_response

        class _Interactions:
            def __init__(self, outer: "_FakeInteractionsClient") -> None:
                self._outer = outer

            async def create(self, **kwargs: Any) -> Any:
                self._outer.interaction_calls.append(kwargs)
                return interaction_response

        class _Aio:
            def __init__(self, outer: "_FakeInteractionsClient") -> None:
                self._outer = outer
                self.models = _Models(outer)
                if include_interactions:
                    self.interactions = _Interactions(outer)

            async def aclose(self) -> None:
                self._outer.aio_closed = True

        self.aio = _Aio(self)


@_requires_google_genai
@pytest.mark.parametrize("tier", ["flex", "standard", "priority"])
@pytest.mark.anyio
async def test_google_genai_service_tier_and_caching_config(tier: ServiceTier) -> None:
    """GoogleGenAIClient forwards ServiceTier and cached_content overrides to GenerateContentConfig."""
    fake_sdk = FakeStreamClient([])
    client = GoogleGenAIClient(
        client=fake_sdk,
        service_tier="standard",
        cached_content="cachedContents/init-cache",
    )
    options = GenerationOptions(service_tier=tier, cache_key="cachedContents/turn-cache")

    _ = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[], options=options)]
    config: Any = fake_sdk.recorded_calls[0]["config"]
    assert config.service_tier == types.ServiceTier(tier)
    assert config.cached_content == "cachedContents/turn-cache"

    _ = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[],
            tools=[],
            options=GenerationOptions(prompt_caching=False),
        )
    ]
    suppressed_config: Any = fake_sdk.recorded_calls[1]["config"]
    assert suppressed_config.cached_content is None


@_requires_google_genai
@pytest.mark.parametrize(
    ("schema_kind", "schema_input"),
    [
        ("dict", {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}),
        ("struct", _StructuredOutputItem),
        ("genai_schema", "USE_GENAI_SCHEMA"),
    ],
)
@pytest.mark.anyio
async def test_google_genai_response_schema_config(schema_kind: str, schema_input: Any) -> None:
    """GoogleGenAIClient maps dict, msgspec.Struct, and types.Schema onto GenerateContentConfig."""
    fake_sdk = FakeStreamClient([])
    resolved_input = (
        types.Schema(type=types.Type.OBJECT, properties={"ok": types.Schema(type=types.Type.BOOLEAN)})
        if schema_input == "USE_GENAI_SCHEMA"
        else schema_input
    )
    client = GoogleGenAIClient(client=fake_sdk, response_schema=resolved_input)

    _ = [d async for d in client.stream_turn(system_instruction=None, messages=[], tools=[])]
    config: Any = fake_sdk.recorded_calls[0]["config"]
    assert config.response_mime_type == "application/json"
    if schema_kind == "genai_schema":
        assert config.response_schema == resolved_input
        assert config.response_json_schema is None
    elif schema_kind == "dict":
        assert config.response_json_schema == resolved_input
    else:
        assert config.response_json_schema["type"] == "object"
        assert "answer" in config.response_json_schema["properties"]
        assert "score" in config.response_json_schema["properties"]


@_requires_google_genai
@pytest.mark.anyio
async def test_google_genai_multimodal_parts_and_usage_metadata() -> None:
    """GoogleGenAIClient translates multimodal ContentPart entries and extracts full terminal usage."""
    final_chunk = types.GenerateContentResponse(
        model_version="gemini-3.8-flash-001",
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text="Multimodal ok")]),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=20,
            candidates_token_count=8,
            thoughts_token_count=3,
            cached_content_token_count=12,
        ),
    )
    fake_sdk = FakeStreamClient([final_chunk])
    client = GoogleGenAIClient(client=fake_sdk)

    user_msg = AgentMessage(
        role="user",
        content="Describe these inputs",
        parts=[
            ContentPart(type="bytes", data=b"\x89PNG\r\n", mime_type="image/png", filename="img.png"),
            ContentPart(type="uri", uri="gs://bucket/spec.pdf", mime_type="application/pdf"),
        ],
    )
    deltas = [d async for d in client.stream_turn(system_instruction=None, messages=[user_msg], tools=[])]

    contents = fake_sdk.recorded_calls[0]["contents"]
    assert len(contents) == 1
    parts = contents[0].parts
    assert parts[0].text == "Describe these inputs"
    assert parts[1].inline_data is not None
    assert parts[1].inline_data.data == b"\x89PNG\r\n"
    assert parts[1].inline_data.mime_type == "image/png"
    assert parts[2].file_data is not None
    assert parts[2].file_data.file_uri == "gs://bucket/spec.pdf"
    assert parts[2].file_data.mime_type == "application/pdf"

    assert len(deltas) == 2
    assert deltas[0].event_type == "delta"
    assert deltas[0].text == "Multimodal ok"
    usage_delta = deltas[1]
    assert usage_delta.event_type == "usage"
    assert usage_delta.prompt_tokens == 20
    assert usage_delta.completion_tokens == 8
    assert usage_delta.thought_tokens == 3
    assert usage_delta.cached_input_tokens == 12
    assert usage_delta.finish_reason == "STOP"
    assert usage_delta.response_model == "gemini-3.8-flash-001"


@pytest.mark.parametrize(
    ("client_tier", "options"),
    [
        ("deferred", None),
        (None, GenerationOptions(service_tier="deferred")),
        (None, GenerationOptions(service_tier="deferred", stream=True)),
        ("deferred", GenerationOptions(stream=True)),
    ],
)
@pytest.mark.anyio
async def test_google_genai_deferred_tier_rejects_streaming(
    client_tier: ServiceTier | None,
    options: GenerationOptions | None,
) -> None:
    """GoogleGenAIClient fails closed with ValueError when service_tier='deferred' is combined with streaming."""
    fake_sdk = _FakeInteractionsClient()
    client = GoogleGenAIClient(client=fake_sdk, service_tier=client_tier)

    stream = client.stream_turn(
        system_instruction=None,
        messages=[AgentMessage(role="user", content="hello")],
        tools=[],
        options=options,
    )
    with pytest.raises(ValueError, match="deferred"):
        _ = [d async for d in stream]

    assert fake_sdk.stream_calls == []
    assert fake_sdk.interaction_calls == []


@pytest.mark.anyio
async def test_google_genai_deferred_tier_uses_interactions_create_when_non_streaming() -> None:
    """GoogleGenAIClient invokes aio.interactions.create when service_tier='deferred' and stream=False."""
    interaction = SimpleNamespace(
        status="completed",
        model="gemini-3.8-flash",
        steps=[
            SimpleNamespace(type="thought", summary=[SimpleNamespace(text="Planning deferred step")]),
            SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="Deferred answer")]),
            SimpleNamespace(type="function_call", id="fc-1", name="lookup", arguments={"id": "42"}),
        ],
        usage=SimpleNamespace(
            total_input_tokens=30,
            total_output_tokens=14,
            total_thought_tokens=5,
            total_cached_tokens=10,
        ),
    )
    fake_sdk = _FakeInteractionsClient(interaction_response=interaction)
    client = GoogleGenAIClient(
        client=fake_sdk,
        cached_content="cachedContents/deferred-cache",
    )
    client._types_module = _MinimalTypesDouble()

    def lookup(record_id: str) -> str:
        """Lookup record."""
        return record_id

    deltas = [
        d
        async for d in client.stream_turn(
            system_instruction="Be thorough",
            messages=[
                AgentMessage(role="system", content="Extra context"),
                AgentMessage(
                    role="user",
                    content="Inspect",
                    parts=[
                        ContentPart(type="bytes", data=b"png", mime_type="image/png"),
                        ContentPart(type="uri", uri="gs://bucket/doc.pdf", mime_type="application/pdf"),
                    ],
                ),
            ],
            tools=[Tool(lookup)],
            options=GenerationOptions(
                service_tier="deferred",
                stream=False,
                temperature=0.3,
                max_tokens=512,
                thinking_level="HIGH",
                include_thoughts=True,
                response_schema=_StructuredOutputItem,
            ),
        )
    ]

    assert len(fake_sdk.interaction_calls) == 1
    call = fake_sdk.interaction_calls[0]
    assert call["model"] == "gemini-3.8-flash"
    assert call["service_tier"] == "deferred"
    assert call["stream"] is False
    assert call["system_instruction"] == "Be thorough\n\nExtra context"
    assert call["cached_content"] == "cachedContents/deferred-cache"
    assert call["generation_config"] == {
        "temperature": 0.3,
        "max_output_tokens": 512,
        "thinking_level": "high",
        "thinking_summaries": "auto",
    }
    assert call["response_format"]["mime_type"] == "application/json"
    assert call["response_format"]["schema"]["type"] == "object"
    assert call["tools"][0]["name"] == "lookup"
    assert call["input"][0]["type"] == "user_input"
    assert [block["type"] for block in call["input"][0]["content"]] == ["text", "image", "document"]

    assert [d.event_type for d in deltas] == ["thought", "delta", "tool_call", "usage"]
    assert deltas[0].thought == "Planning deferred step"
    assert deltas[1].text == "Deferred answer"
    assert deltas[2].tool_name == "lookup"
    assert deltas[2].call_id == "fc-1"
    assert deltas[2].arguments == {"id": "42"}
    assert deltas[3].prompt_tokens == 30
    assert deltas[3].completion_tokens == 14
    assert deltas[3].thought_tokens == 5
    assert deltas[3].cached_input_tokens == 10
    assert deltas[3].finish_reason == "completed"
    assert deltas[3].response_model == "gemini-3.8-flash"


@pytest.mark.anyio
async def test_google_genai_deferred_tier_missing_interactions_raises_value_error() -> None:
    """GoogleGenAIClient raises ValueError clearly if client.aio lacks interactions.create."""
    fake_sdk = _FakeInteractionsClient(include_interactions=False)
    client = GoogleGenAIClient(client=fake_sdk)
    client._types_module = _MinimalTypesDouble()

    with pytest.raises(ValueError, match=r"aio\.interactions\.create"):
        _ = [
            d
            async for d in client.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="hi")],
                tools=[],
                options=GenerationOptions(service_tier="deferred", stream=False),
            )
        ]


@pytest.mark.anyio
async def test_google_genai_minimal_types_double_and_unary_non_deferred() -> None:
    """GoogleGenAIClient gracefully skips unsupported config fields on minimal types doubles."""
    unary = SimpleNamespace(
        model_version="gemini-3.8-flash-lite",
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[SimpleNamespace(text="Unary ok", thought=False, function_call=None)]),
                finish_reason="STOP",
            )
        ],
        usage_metadata=SimpleNamespace(
            prompt_token_count=7,
            candidates_token_count=2,
            thoughts_token_count=0,
            cached_content_token_count=4,
        ),
    )
    fake_sdk = _FakeInteractionsClient(unary_response=unary)
    client = GoogleGenAIClient(client=fake_sdk)
    client._types_module = _MinimalTypesDouble()

    deltas = [
        d
        async for d in client.stream_turn(
            system_instruction=None,
            messages=[
                AgentMessage(
                    role="user",
                    content="",
                    parts=[
                        ContentPart(type="text", text="Check"),
                        ContentPart(type="bytes", data=b"raw", mime_type="application/octet-stream"),
                        ContentPart(type="uri", uri="https://example.com/a.pdf", mime_type="application/pdf"),
                    ],
                )
            ],
            tools=[],
            options=GenerationOptions(
                service_tier="priority",
                response_schema=_StructuredOutputItem,
                cache_key="cachedContents/k1",
                stream=False,
            ),
        )
    ]

    assert len(fake_sdk.unary_calls) == 1
    config = fake_sdk.unary_calls[0]["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema["type"] == "object"
    assert config.cached_content == "cachedContents/k1"
    assert [d.event_type for d in deltas] == ["delta", "usage"]
    assert deltas[1].cached_input_tokens == 4
    assert deltas[1].finish_reason == "STOP"
    assert deltas[1].response_model == "gemini-3.8-flash-lite"


@pytest.mark.anyio
async def test_google_genai_client_aclose_ownership_semantics() -> None:
    """GoogleGenAIClient.aclose closes owned resources only and never closes caller-supplied clients."""
    caller_http = httpx2.AsyncClient()
    fake_sdk = _FakeInteractionsClient()
    borrowed_client = GoogleGenAIClient(client=fake_sdk, http_client=caller_http)
    await borrowed_client.aclose()
    assert fake_sdk.aio_closed is False
    assert caller_http.is_closed is False

    owned_http = httpx2.AsyncClient()
    owned_sdk = _FakeInteractionsClient()
    owned_wrapper = GoogleGenAIClient(api_key="test-token-placeholder")
    owned_wrapper._client = owned_sdk
    owned_wrapper._owns_client = True
    owned_wrapper._owned_http_client = owned_http
    async with owned_wrapper as entered:
        assert entered is owned_wrapper
    assert owned_sdk.aio_closed is True
    assert owned_http.is_closed is True
    await caller_http.aclose()


@_requires_google_genai
@pytest.mark.anyio
async def test_google_genai_client_real_sdk_aclose_preserves_caller_http_client() -> None:
    """GoogleGenAIClient closes internally constructed SDK client without closing caller http_client."""
    caller_http = httpx2.AsyncClient()
    client = GoogleGenAIClient(api_key="test-token-placeholder", http_client=caller_http)
    sdk_client, _ = client._ensure_client()
    assert sdk_client is not None
    await client.aclose()
    assert client._client is None
    assert caller_http.is_closed is False
    await caller_http.aclose()


@pytest.mark.anyio
async def test_google_genai_three_kwarg_and_stream_turn_with_options_compatibility() -> None:
    """GoogleGenAIClient preserves 3-kwarg stream_turn calls alongside stream_turn_with_options."""
    unary = SimpleNamespace(
        candidates=[SimpleNamespace(content=None, finish_reason="STOP")],
        usage_metadata=None,
        model_version="gemini-3.8-flash",
    )
    fake_sdk = _FakeInteractionsClient(
        stream_chunks=[unary],
    )
    client = GoogleGenAIClient(client=fake_sdk)
    client._types_module = _MinimalTypesDouble()

    direct_deltas = [
        d
        async for d in client.stream_turn(
            system_instruction="sys",
            messages=[AgentMessage(role="user", content="ping")],
            tools=[],
        )
    ]
    opts_deltas = [
        d
        async for d in stream_turn_with_options(
            client,
            system_instruction="sys",
            messages=[AgentMessage(role="user", content="ping")],
            tools=[],
            options=GenerationOptions(service_tier="flex"),
        )
    ]
    assert len(fake_sdk.stream_calls) == 2
    assert direct_deltas[-1].event_type == "usage"
    assert direct_deltas[-1].finish_reason == "STOP"
    assert opts_deltas[-1].response_model == "gemini-3.8-flash"

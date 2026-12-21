"""Unit tests for model provider adapters and codecs."""

import base64
import builtins
import struct
import sys
import types
import zlib
from collections.abc import AsyncIterator, Callable
from typing import Any, cast, get_args

import httpx2
import msgspec
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.agent.models import (
    GenerationOptions,
    ModelCapabilities,
    ModelClient,
    ModelDelta,
    stream_turn_with_options,
)
from litestar_mcp.agent.providers import (
    AnthropicProvider,
    AwsCredentials,
    AzureOpenAIProvider,
    BedrockProvider,
    GoogleProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
    OpenRouterProvider,
    ProviderHTTPError,
    ProviderStreamError,
    WireHistoryMemo,
)
from litestar_mcp.agent.providers._eventstream import EventStreamDecoder, EventStreamFrameError
from litestar_mcp.agent.providers._http import (
    ProviderDialect,
    ProviderTransport,
    normalize_output_schema,
    validate_service_tier,
)
from litestar_mcp.agent.providers._sigv4 import SigV4Credentials, _percent_decode, sign_sigv4_headers
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.sessions import LitestarStoreSessionStore
from litestar_mcp.agent.spec import Agent, AgentMessage, ContentPart, ProviderReplay
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import ToolCall, ToolResult, tool

_FIXED_NOW = 1_700_000_000


class _ChunkedByteStream(httpx2.AsyncByteStream):
    """Yield pre-split byte chunks asynchronously for streaming transport tests."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _sse_bytes(events: list[tuple[str | None, str]]) -> bytes:
    parts: list[str] = []
    for event_name, data in events:
        if event_name is not None:
            parts.append(f"event: {event_name}\n")
        parts.append(f"data: {data}\n\n")
    return "".join(parts).encode("utf-8")


def _encode_eventstream_header(name: str, value: str) -> bytes:
    name_bytes = name.encode("utf-8")
    value_bytes = value.encode("utf-8")
    return bytes([len(name_bytes)]) + name_bytes + bytes([7]) + struct.pack(">H", len(value_bytes)) + value_bytes


def _encode_eventstream_message(
    headers: list[tuple[str, str]],
    payload: bytes,
) -> bytes:
    header_bytes = b"".join(_encode_eventstream_header(k, v) for k, v in headers)
    total_len = 12 + len(header_bytes) + len(payload) + 4
    prelude = struct.pack(">II", total_len, len(header_bytes))
    prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    body = prelude + prelude_crc + header_bytes + payload
    message_crc = struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    return body + message_crc


def _bedrock_event(event_type: str, payload: dict[str, Any]) -> bytes:
    return _encode_eventstream_message(
        [(":message-type", "event"), (":event-type", event_type)],
        encode_json(payload),
    )


def _bedrock_exception(exception_type: str, payload: dict[str, Any]) -> bytes:
    return _encode_eventstream_message(
        [(":message-type", "exception"), (":exception-type", exception_type)],
        encode_json(payload),
    )


def _sse_response(body: bytes) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def _mock_client(handler: Callable[[httpx2.Request], httpx2.Response]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def _collect(iterator: AsyncIterator[ModelDelta]) -> list[ModelDelta]:
    return [delta async for delta in iterator]


@tool(name="lookup_weather", description="Fetch current weather for a city.")
def _weather_tool(city: str) -> dict[str, str]:
    return {"city": city, "condition": "sunny"}


@tool(name="lookup_forecast", description="Fetch multi-day forecast for a city.")
def _forecast_tool(city: str) -> dict[str, str]:
    return {"city": city, "forecast": "clear"}


@pytest.mark.parametrize("bad_capacity", [0, -5, True, False])
def test_wire_history_memo_rejects_invalid_capacity(bad_capacity: Any) -> None:
    with pytest.raises(ValueError, match="capacity"):
        WireHistoryMemo(bad_capacity)


def test_wire_history_memo_identity_variant_and_lru_eviction() -> None:
    memo = WireHistoryMemo(capacity=2)
    calls = 0

    def build(msg: AgentMessage) -> str:
        nonlocal calls
        calls += 1
        return f"wire:{msg.content}:{calls}"

    m1 = AgentMessage(role="user", content="one")
    m2 = AgentMessage(role="user", content="two")
    m3 = AgentMessage(role="user", content="three")
    m1_copy = AgentMessage(role="user", content="one")

    first = memo.fragment(m1, "v1", build)
    assert memo.fragment(m1, "v1", build) == first
    assert calls == 1

    assert memo.fragment(m1_copy, "v1", build) != first
    assert calls == 2

    memo.fragment(m1, "v1", build)
    memo.fragment(m2, "v1", build)
    memo.fragment(m1, "v1", build)
    memo.fragment(m3, "v1", build)
    assert calls == 4

    assert memo.fragment(m1, "v1", build) == first
    assert calls == 4
    memo.fragment(m2, "v1", build)
    assert calls == 5


def test_sigv4_matches_reference_vectors() -> None:
    arn_creds = SigV4Credentials(
        service="bedrock",
        region="us-east-1",
        access_key_id="AKIDEXAMPLE",
        secret_access_key="secret",
    )
    arn_url = "https://bedrock-runtime.us-east-1.amazonaws.com/model/arn%3Aaws%3Abedrock%3Aus-east-1%3A123%3Ainference-profile%2Fus.anthropic.claude/converse-stream"
    arn_headers = sign_sigv4_headers(
        arn_creds,
        "POST",
        arn_url,
        b"{}",
        "application/json",
        now_unix=_FIXED_NOW,
    )
    assert arn_headers["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20231114/us-east-1/bedrock/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, "
        "Signature=74e134f3d9783a4f674a927d5175ada15c39a844a5ee9584942e61e14937f1c0"
    )

    session_creds = SigV4Credentials(
        service="bedrock",
        region="us-east-1",
        access_key_id="AKIDEXAMPLE",
        secret_access_key="test-secret",
        session_token="session-token-test",
    )
    colon_url = "https://bedrock-runtime.us-east-1.amazonaws.com/model/anthropic.claude-3-5-sonnet-20240620-v1%3A0/converse-stream?b=2&a=1"
    colon_headers = sign_sigv4_headers(
        session_creds,
        "POST",
        colon_url,
        b'{"messages":[]}',
        "application/json",
        now_unix=_FIXED_NOW,
    )
    assert colon_headers["x-amz-security-token"] == "session-token-test"
    assert colon_headers["x-amz-date"] == "20231114T221320Z"
    assert (
        "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date;x-amz-security-token"
        in colon_headers["authorization"]
    )

    s3_creds = SigV4Credentials(
        service="s3",
        region="us-east-1",
        access_key_id="AKIDEXAMPLE",
        secret_access_key="test-secret",
    )
    bedrock_headers = sign_sigv4_headers(
        SigV4Credentials(
            service="bedrock",
            region="us-east-1",
            access_key_id="AKIDEXAMPLE",
            secret_access_key="test-secret",
        ),
        "POST",
        "https://example.com/model/a%3Ab",
        b"",
        "application/json",
        now_unix=_FIXED_NOW,
    )
    s3_headers = sign_sigv4_headers(
        s3_creds,
        "POST",
        "https://example.com/model/a%3Ab",
        b"",
        "application/json",
        now_unix=_FIXED_NOW,
    )
    assert bedrock_headers["authorization"] != s3_headers["authorization"]


def test_sigv4_redacts_secrets_and_validates_inputs() -> None:
    creds = SigV4Credentials(
        service="bedrock",
        region="us-east-1",
        access_key_id="AKID",
        secret_access_key="super-secret",
        session_token="token-secret",
    )
    rendered = repr(creds)
    assert "AKID" in rendered
    assert "super-secret" not in rendered
    assert "token-secret" not in rendered

    aws_creds = AwsCredentials(
        access_key_id="AKID",
        secret_access_key="super-secret",
        session_token="token-secret",
    )
    assert "super-secret" not in repr(aws_creds)
    assert "token-secret" not in repr(aws_creds)

    with pytest.raises(ValueError, match="Invalid URL"):
        sign_sigv4_headers(creds, "POST", "not-a-url", b"", "application/json", now_unix=_FIXED_NOW)
    with pytest.raises(ValueError, match="Invalid timestamp"):
        sign_sigv4_headers(creds, "POST", "https://example.com/", b"", "application/json", now_unix=10**18)


def test_eventstream_decoder_handles_splits_and_corrupt_frames() -> None:
    first = _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Hi"}})
    second = _bedrock_exception("throttlingException", {"message": "slow"})
    combined = first + second

    decoder = EventStreamDecoder(1_048_576)
    decoded = (
        decoder.feed(combined[:7])
        + decoder.feed(combined[7 : len(first) + 3])
        + decoder.feed(combined[len(first) + 3 :])
    )
    decoder.finish()
    assert len(decoded) == 2
    assert decoded[0].message_type == "event"
    assert decoded[0].event_type == "contentBlockDelta"
    assert decoded[1].message_type == "exception"
    assert decoded[1].exception_type == "throttlingException"

    bad_prelude = bytearray(first)
    bad_prelude[9] ^= 0xFF
    with pytest.raises(EventStreamFrameError, match="prelude CRC"):
        EventStreamDecoder(1_048_576).feed(bytes(bad_prelude))

    bad_message = bytearray(first)
    bad_message[-5] ^= 0xFF
    with pytest.raises(EventStreamFrameError, match="message CRC"):
        EventStreamDecoder(1_048_576).feed(bytes(bad_message))

    with pytest.raises(EventStreamFrameError, match="exceeds size limit"):
        EventStreamDecoder(32).feed(first)

    truncated = EventStreamDecoder(1_048_576)
    truncated.feed(first[:-1])
    with pytest.raises(EventStreamFrameError, match="truncated"):
        truncated.finish()


@pytest.mark.parametrize(
    "provider",
    [
        AnthropicProvider(api_key="k"),
        OpenAIProvider(api_key="k"),
        AzureOpenAIProvider(endpoint="https://example.openai.azure.com", api_key="k"),
        OpenAICompatibleProvider(api_key="k"),
        OpenRouterProvider(api_key="k"),
        OllamaProvider(),
        BedrockProvider(region="us-east-1", api_key="k"),
        GoogleProvider(api_key="test-token-placeholder"),
        GoogleProvider(vertexai=True, project="proj-1", location="global"),
    ],
)
def test_providers_satisfy_model_client_protocol(provider: Any) -> None:
    assert isinstance(provider, ModelClient)


@pytest.mark.parametrize(
    ("provider", "expected_model"),
    [
        (GoogleProvider(api_key="k"), "gemini-4-hydrogen"),
        (AnthropicProvider(api_key="k"), "claude-sonnet-5-5"),
        (OpenAIProvider(api_key="k"), "gpt-6.2-sol"),
        (AzureOpenAIProvider(endpoint="https://example.openai.azure.com", api_key="k"), "gpt-6.2-sol"),
        (OpenAICompatibleProvider(api_key="k"), "gpt-6.2-sol"),
        (OpenAICompatibleProvider(profile="openai", api_key="k"), "gpt-6.2-sol"),
        (OpenAICompatibleProvider(profile="groq", api_key="k"), "openai/gpt-oss-120b"),
        (OpenAICompatibleProvider(profile="deepseek", api_key="k"), "deepseek-flash"),
        (OpenAICompatibleProvider(profile="mistral", api_key="k"), "mistral-large-latest"),
        (OpenAICompatibleProvider(profile="xai", api_key="k"), "grok-4.7"),
        (OpenAICompatibleProvider(profile="openrouter", api_key="k"), "google/gemini-4-hydrogen"),
        (OpenRouterProvider(api_key="k"), "google/gemini-4-hydrogen"),
        (OllamaProvider(), "gemma4"),
        (BedrockProvider(region="us-east-1", api_key="k"), "global.anthropic.claude-sonnet-5-5"),
    ],
)
def test_provider_default_models(provider: Any, expected_model: str) -> None:
    assert provider.model == expected_model


def test_openai_compatible_vllm_profile_requires_explicit_model() -> None:
    with pytest.raises(ValueError, match="requires an explicit model name"):
        OpenAICompatibleProvider(profile="vllm")


@pytest.mark.anyio
async def test_anthropic_streaming_signed_replay_and_runtime_persistence() -> None:
    captured: list[dict[str, Any]] = []
    first_stream = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":10,"output_tokens":1,"cache_read_input_tokens":2,"cache_creation_input_tokens":3}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig-1"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":1,"content_block":{"type":"redacted_thinking","data":"opaque"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":1}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":2,"content_block":{"type":"text","text":""}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"Checking"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":2}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":3,"content_block":{"type":"tool_use","id":"tu_1","name":"lookup_weather","input":{}}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":3,"delta":{"type":"input_json_delta","partial_json":"{\\"city\\":"}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":3,"delta":{"type":"input_json_delta","partial_json":"\\"Paris\\"}"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":3}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":9}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )
    second_stream = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":20,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"Sunny in Paris."}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )
    responses = [first_stream, second_stream]

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["x-api-key"] == "secret-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        captured.append(decode_json(request.content))
        body = responses.pop(0)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedByteStream([body[:40], body[40:]]),
        )

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider(
            "claude-x",
            api_key="secret-key",
            thinking={"type": "enabled", "budget_tokens": 1024},
            output_config={"effort": "medium"},
            client=http_client,
            replay_scope="test",
        )
        session_store = LitestarStoreSessionStore(MemoryStore())
        agent = Agent(name="assistant", instructions="Be brief.", tools=[_weather_tool], model=provider)
        runtime = AgentRuntime(agent, sessions=session_store)

        result = await runtime.run_turn(TurnRequest(user_message="Weather in Paris?", session_id="s1"))

    assert result.output == "CheckingSunny in Paris."
    assert result.token_usage["prompt_tokens"] == 35
    assert result.token_usage["completion_tokens"] == 13
    assert result.token_usage["cached_input_tokens"] == 2
    assert result.token_usage["cache_write_input_tokens"] == 3
    assert captured[0]["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    assert captured[0]["output_config"] == {"effort": "medium"}

    replayed_assistant = captured[1]["messages"][1]
    assert replayed_assistant["role"] == "assistant"
    assert replayed_assistant["content"][0]["signature"] == "sig-1"
    assert replayed_assistant["content"][1] == {"type": "redacted_thinking", "data": "opaque"}
    assert replayed_assistant["content"][3]["input"] == {"city": "Paris"}

    replayed_tool = captured[1]["messages"][2]
    assert replayed_tool["role"] == "user"
    assert replayed_tool["content"][0]["type"] == "tool_result"
    assert replayed_tool["content"][0]["tool_use_id"] == "tu_1"

    persisted = await session_store.load("anonymous", result.session_id)
    assert persisted is not None
    assert persisted[1].provider_replay is not None
    assert persisted[1].provider_replay.provider_key == provider.replay_key


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("frames", "exc_type", "pattern"),
    [
        (['{"type":"error","error":{"type":"overloaded_error"}}'], ProviderHTTPError, "529"),
        (['{"type":"error","error":{"type":"rate_limit_error"}}'], ProviderHTTPError, "429"),
        (['{"type":"error","error":{"type":"invalid_request_error"}}'], ProviderStreamError, "stream error"),
        (
            [
                '{"type":"message_start","message":{"model":"c"}}',
                '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"x"}}',
            ],
            ProviderStreamError,
            "closed or unknown block",
        ),
        (
            [
                '{"type":"message_start","message":{"model":"c"}}',
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                '{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{}"}}',
            ],
            ProviderStreamError,
            "non-tool block",
        ),
        (
            [
                '{"type":"message_start","message":{"model":"c"}}',
                '{"type":"message_delta","delta":{"stop_reason":"tool_use"}}',
                '{"type":"message_stop"}',
            ],
            ProviderStreamError,
            "did not complete",
        ),
        (['{"type":"message_start","message":{"model":"c"}}'], ProviderStreamError, "message_stop"),
    ],
)
async def test_anthropic_stream_errors(frames: list[str], exc_type: type[Exception], pattern: str) -> None:
    payload = _sse_bytes([(None, frame) for frame in frames])
    async with _mock_client(lambda _: _sse_response(payload)) as http_client:
        provider = AnthropicProvider("claude-x", api_key="k", client=http_client)
        with pytest.raises(exc_type, match=pattern):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


def test_anthropic_config_validation_and_env_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-secret")
    assert AnthropicProvider("claude-x").api_key == "env-secret"
    assert AnthropicProvider("claude-x", base_url="https://proxy.example.com/v1").api_key is None
    with pytest.raises(ValueError, match="max_tokens"):
        AnthropicProvider("claude-x", max_tokens=0)
    with pytest.raises(ValueError, match="max_tokens"):
        AnthropicProvider("claude-x", max_tokens=True)


@pytest.mark.anyio
async def test_openai_responses_streaming_replay_and_suffix() -> None:
    sse = _sse_bytes(
        [
            (None, '{"type":"response.reasoning_summary_text.delta","delta":"plan"}'),
            (
                None,
                '{"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"rs_1","encrypted_content":"enc-blob"}}',
            ),
            (None, '{"type":"response.output_text.delta","delta":"He"}'),
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":10,"output_tokens":6,"output_tokens_details":{"reasoning_tokens":2},"input_tokens_details":{"cached_tokens":3}},"output":[{"type":"reasoning","id":"rs_1"},{"type":"message","content":[{"type":"output_text","text":"Hello"}]},{"type":"function_call","call_id":"c1","name":"lookup_weather","arguments":"{\\"city\\":\\"Rome\\"}","status":"completed"}]}}',
            ),
        ]
    )
    requests_seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(decode_json(request.content))
        return _sse_response(sse)

    async with _mock_client(handler) as http_client:
        provider = OpenAIProvider(
            "gpt-5",
            api_key="oa-key",
            reasoning={"effort": "high", "summary": "concise"},
            client=http_client,
            replay_scope="s",
        )
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Sys",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[_weather_tool],
            )
        )
        usage_delta = next(d for d in deltas if d.event_type == "usage")
        assert usage_delta.prompt_tokens == 10
        assert usage_delta.completion_tokens == 4
        assert usage_delta.thought_tokens == 2
        assert usage_delta.cached_input_tokens == 3
        assert usage_delta.finish_reason == "tool_calls"
        assert usage_delta.provider_replay is not None
        assert usage_delta.provider_replay.state["output"][0]["encrypted_content"] == "enc-blob"

        text_chunks = [d.text for d in deltas if d.event_type == "delta"]
        assert text_chunks == ["He", "llo"]
        assert [d.thought for d in deltas if d.event_type == "thought"] == ["plan"]
        tool_deltas = [d for d in deltas if d.event_type == "tool_call"]
        assert len(tool_deltas) == 1
        assert tool_deltas[0].arguments == {"city": "Rome"}

        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[
                    AgentMessage(role="assistant", content="Hello", provider_replay=usage_delta.provider_replay),
                    AgentMessage(
                        role="tool",
                        tool_results=[
                            ToolResult(call_id="c1", name="lookup_weather", content={"temp": 22}),
                            ToolResult(call_id="c2", name="lookup_weather", content={"error": "boom"}, is_error=True),
                        ],
                    ),
                ],
                tools=[],
            )
        )

    assert requests_seen[0]["store"] is False
    assert requests_seen[0]["include"] == ["reasoning.encrypted_content"]
    assert requests_seen[0]["reasoning"] == {"effort": "high", "summary": "concise"}
    assert requests_seen[1]["input"][0]["encrypted_content"] == "enc-blob"
    assert requests_seen[1]["input"][-2] == {
        "type": "function_call_output",
        "call_id": "c1",
        "output": '{"temp":22}',
    }
    assert requests_seen[1]["input"][-1] == {
        "type": "function_call_output",
        "call_id": "c2",
        "output": '{"error":"boom"}',
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("frames", "pattern"),
    [
        (
            [
                '{"type":"response.output_text.delta","delta":"Hx"}',
                '{"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"Hello"}]}]}}',
            ],
            "differs from streamed text",
        ),
        (['{"type":"response.failed","response":{"usage":{"input_tokens":1,"output_tokens":0}}}'], "did not complete"),
        (
            [
                '{"type":"response.completed","response":{"status":"completed","output":[{"type":"function_call","call_id":"c","name":"f","arguments":"{}","status":"in_progress"}]}}'
            ],
            "incomplete function call",
        ),
        (['{"type":"error","message":"x"}'], "stream error"),
        (['{"type":"response.output_text.delta","delta":"a"}'], "without a terminal event"),
        (["[DONE]"], "without a terminal event"),
        (
            [
                '{"type":"response.completed","response":{"status":"completed","output":[{"type":"function_call","call_id":"c","name":"f","arguments":"[1]"}]}}'
            ],
            "JSON object",
        ),
    ],
)
async def test_openai_responses_errors(frames: list[str], pattern: str) -> None:
    sse = _sse_bytes([(None, frame) for frame in frames])
    async with _mock_client(lambda _: _sse_response(sse)) as http_client:
        provider = OpenAIProvider("gpt-5", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match=pattern):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


@pytest.mark.anyio
async def test_azure_openai_provider_auth_and_env_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://contoso.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-secret")

    trusted = AzureOpenAIProvider("gpt-5-deploy")
    assert trusted.url == "https://contoso.openai.azure.com/openai/v1/responses"
    assert trusted.api_key == "az-secret"

    untrusted = AzureOpenAIProvider("gpt-5-deploy", endpoint="https://evil.example.com")
    assert untrusted.api_key == ""

    with pytest.raises(ValueError, match="API key or an access-token"):
        AzureOpenAIProvider("d", endpoint="https://contoso.openai.azure.com", api_key="k", token_provider=lambda: "t")

    async def fetch_token() -> str:
        return "entra-token"

    seen_auth: list[str] = []
    done_sse = _sse_bytes([(None, '{"type":"response.completed","response":{"status":"completed","output":[]}}')])

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_auth.append(request.headers["authorization"])
        return _sse_response(done_sse)

    async with _mock_client(handler) as http_client:
        provider = AzureOpenAIProvider(
            "gpt-5-deploy",
            endpoint="https://contoso.services.ai.azure.com/openai/v1/",
            token_provider=fetch_token,
            client=http_client,
        )
        assert provider.url == "https://contoso.services.ai.azure.com/openai/v1/responses"
        await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
    assert seen_auth == ["Bearer entra-token"]


@pytest.mark.parametrize(
    ("profile", "expected_url", "env_var", "has_include_usage"),
    [
        ("openai", "https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY", True),
        ("groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY", False),
        ("deepseek", "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY", True),
        ("mistral", "https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY", False),
        ("xai", "https://api.x.ai/v1/chat/completions", "XAI_API_KEY", False),
        ("vllm", "http://localhost:8000/v1/chat/completions", "VLLM_API_KEY", True),
        ("openrouter", "https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY", False),
    ],
)
def test_chat_profiles_and_env_gating(
    monkeypatch: pytest.MonkeyPatch,
    profile: Any,
    expected_url: str,
    env_var: str,
    has_include_usage: bool,
) -> None:
    monkeypatch.setenv(env_var, f"tok-{profile}")
    provider = OpenAICompatibleProvider("m", profile=profile)
    assert provider.url == expected_url
    assert provider.api_key == f"tok-{profile}"
    assert ("stream_options" in provider._options) is has_include_usage

    custom = OpenAICompatibleProvider("m", profile=profile, base_url="https://custom.local/v1")
    assert custom.api_key is None


@pytest.mark.anyio
async def test_openrouter_reasoning_details_cost_and_routing_key() -> None:
    p_a = OpenRouterProvider("anthropic/claude", api_key="k", provider_policy={"order": ["Anthropic"]})
    p_b = OpenRouterProvider("anthropic/claude", api_key="k", provider_policy={"order": ["Bedrock"]})
    assert p_a.replay_key != p_b.replay_key

    sse = _sse_bytes(
        [
            (
                None,
                '{"model":"anthropic/claude","provider":"Anthropic","choices":[{"delta":{"reasoning":"Think","reasoning_details":[{"type":"reasoning.text","text":"Think","signature":"sig1"}]}}]}',
            ),
            (
                None,
                '{"choices":[{"delta":{"reasoning_details":[{"type":"reasoning.encrypted","data":"enc"}],"content":"Hi"}}]}',
            ),
            (
                None,
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{\\"q\\": "}}]}}]}',
            ),
            (
                None,
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"x\\"}"}}]},"finish_reason":"tool_calls"}]}',
            ),
            (
                None,
                '{"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":8,"completion_tokens_details":{"reasoning_tokens":3},"cost":0.1}}',
            ),
            (None, "[DONE]"),
        ]
    )
    async with _mock_client(lambda _: _sse_response(sse)) as http_client:
        provider = OpenRouterProvider("anthropic/claude", api_key="k", client=http_client, replay_scope="r")
        deltas = await _collect(provider.stream_turn(system_instruction="sys", messages=[], tools=[]))

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 20
    assert usage.completion_tokens == 5
    assert usage.thought_tokens == 3
    assert usage.cost_usd == pytest.approx(0.1)
    assert usage.provider_replay is not None
    assert len(usage.provider_replay.state["reasoning_details"]) == 2
    assert usage.provider_replay.state["routed_provider"] == "Anthropic"
    assert [d.text for d in deltas if d.event_type == "delta"] == ["Hi"]
    assert [d.arguments for d in deltas if d.event_type == "tool_call"] == [{"q": "x"}]


@pytest.mark.anyio
async def test_mistral_native_args_content_parts_and_call_aliasing() -> None:
    sse = _sse_bytes(
        [
            (
                None,
                '{"choices":[{"delta":{"content":[{"type":"thinking","thinking":[{"type":"text","text":"a"}],"closed":false}]}}]}',
            ),
            (None, '{"choices":[{"delta":{"content":[{"type":"thinking","thinking":[{"type":"text","text":"b"}]}]}}]}'),
            (None, '{"choices":[{"delta":{"content":"Answer"}}]}'),
            (
                None,
                '{"choices":[{"delta":{"tool_calls":[{"id":"abcdefghi","function":{"name":"f","arguments":{"x":1}}}]},"finish_reason":"tool_calls"}]}',
            ),
            (None, "[DONE]"),
        ]
    )
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse)

    foreign_id = "call_foreign_long_id"
    history = [
        AgentMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(name="f", call_id=foreign_id, arguments={"k": "v"})],
        ),
        AgentMessage(
            role="tool",
            tool_results=[ToolResult(call_id=foreign_id, name="f", content="ok")],
        ),
    ]
    async with _mock_client(handler) as http_client:
        provider = OpenAICompatibleProvider("mistral-large", profile="mistral", api_key="k", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=history, tools=[]))

    sent_call_id = captured[0]["messages"][0]["tool_calls"][0]["id"]
    sent_result_id = captured[0]["messages"][1]["tool_call_id"]
    assert sent_call_id == sent_result_id
    assert len(sent_call_id) == 9
    assert sent_call_id.isalnum()

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.provider_replay is not None
    content = usage.provider_replay.state["content"]
    assert len(content) == 2
    assert len(content[0]["thinking"]) == 2
    assert content[0]["closed"] is True
    assert content[1] == {"type": "text", "text": "Answer"}
    assert [d.arguments for d in deltas if d.event_type == "tool_call"] == [{"x": 1}]


@pytest.mark.anyio
async def test_deepseek_and_groq_variants() -> None:
    ds_sse = _sse_bytes(
        [
            (None, '{"choices":[{"delta":{"reasoning_content":"r1"}}]}'),
            (
                None,
                '{"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"prompt_cache_hit_tokens":1}}',
            ),
            (None, "[DONE]"),
        ]
    )
    async with _mock_client(lambda _: _sse_response(ds_sse)) as http_client:
        provider = OpenAICompatibleProvider("deepseek-reasoner", profile="deepseek", api_key="k", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
    ds_usage = next(d for d in deltas if d.event_type == "usage")
    assert ds_usage.cached_input_tokens == 1
    assert ds_usage.provider_replay is not None
    assert ds_usage.provider_replay.state["reasoning_content"] == "r1"

    groq_sse = _sse_bytes(
        [
            (
                None,
                '{"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}],"x_groq":{"usage":{"prompt_tokens":3,"completion_tokens":1}}}',
            ),
            (None, "[DONE]"),
        ]
    )
    async with _mock_client(lambda _: _sse_response(groq_sse)) as http_client:
        provider = OpenAICompatibleProvider("llama", profile="groq", api_key="k", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
    groq_usage = next(d for d in deltas if d.event_type == "usage")
    assert groq_usage.prompt_tokens == 3
    assert groq_usage.completion_tokens == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("events", "pattern"),
    [
        ([(None, '{"error":{"message":"x"}}')], "stream error"),
        ([("error", "[DONE]")], "stream error"),
        ([(None, '{"choices":[{"delta":{}},{"delta":{}}]}')], "multiple choices"),
        ([(None, '{"choices":[{"index":1,"delta":{}}]}')], "multiple choices"),
        (
            [
                (None, '{"choices":[{"delta":{},"finish_reason":"stop"}]}'),
                (None, '{"choices":[{"delta":{"content":"late"}}]}'),
            ],
            "after its finished choice",
        ),
        ([(None, '{"choices":[{"delta":{},"finish_reason":5}]}')], "invalid finish reason"),
        ([(None, '{"choices":[{"delta":{"tool_calls":[{"id":"a"}]}}]}')], "without a valid index"),
        ([(None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"type":"code"}]}}]}')], "unsupported tool call"),
        (
            [
                (None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"a"}]}}]}'),
                (None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"b"}]}}]}'),
            ],
            "invalid tool call ID",
        ),
        (
            [
                (None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"a"}}]}}]}'),
                (None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"b"}}]}}]}'),
            ],
            "invalid tool name",
        ),
        (
            [(None, '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":{"x":1}}}]}}]}')],
            "invalid tool arguments",
        ),
        (
            [
                (
                    None,
                    '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"a","function":{"arguments":"{}"}}]},"finish_reason":"tool_calls"}]}',
                ),
                (None, "[DONE]"),
            ],
            "incomplete tool call",
        ),
        (
            [
                (
                    None,
                    '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"a","function":{"name":"f","arguments":"[1]"}}]},"finish_reason":"tool_calls"}]}',
                ),
                (None, "[DONE]"),
            ],
            "JSON object",
        ),
        (
            [
                (
                    None,
                    '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"a","function":{"name":"f","arguments":"{}"}},{"index":1,"id":"a","function":{"name":"g","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}',
                ),
                (None, "[DONE]"),
            ],
            "duplicate tool call IDs",
        ),
        ([(None, '{"choices":[{"delta":{"content":"x"}}]}')], "without a terminal event"),
    ],
)
async def test_chat_completions_stream_errors(events: list[tuple[str | None, str]], pattern: str) -> None:
    sse = _sse_bytes(events)
    async with _mock_client(lambda _: _sse_response(sse)) as http_client:
        provider = OpenAICompatibleProvider("gpt-4o", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match=pattern):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


def test_chat_completions_config_validation() -> None:
    with pytest.raises(ValueError, match="Unknown"):
        OpenAICompatibleProvider("m", profile="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="override runtime"):
        OpenAICompatibleProvider("m", request_options={"stream": False})
    with pytest.raises(ValueError, match="OpenRouter"):
        OpenAICompatibleProvider("m", profile="openai", provider_policy={"allow_fallbacks": True})


@pytest.mark.anyio
async def test_ollama_ndjson_streaming_replay_and_line_bounds() -> None:
    ndjson = (
        b'{"model":"qwen3","message":{"role":"assistant","thinking":"Need ","content":""}}\n'
        b'{"model":"qwen3","message":{"thinking":"weather","content":"Checking"}}\n'
        b'{"model":"qwen3","message":{"content":"","tool_calls":[{"function":{"name":"lookup_weather","arguments":{"city":"Paris"}}}]}}\n'
        b'{"model":"qwen3","done":true,"done_reason":"stop","prompt_eval_count":12,"eval_count":7,"prompt_eval_cached_count":4}\n'
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(decode_json(request.content))
        return httpx2.Response(200, stream=_ChunkedByteStream([ndjson[:33], ndjson[33:111], ndjson[111:]]))

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("qwen3", think="medium", client=http_client, replay_scope="ol")
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Be concise",
                messages=[AgentMessage(role="user", content="Weather?")],
                tools=[_weather_tool],
            )
        )
        usage = next(d for d in deltas if d.event_type == "usage")
        assert usage.prompt_tokens == 12
        assert usage.completion_tokens == 7
        assert usage.cached_input_tokens == 4
        assert usage.provider_replay is not None
        assert usage.provider_replay.state["thinking"] == "Need weather"
        tool_call = next(d for d in deltas if d.event_type == "tool_call")
        assert tool_call.call_id is not None
        assert tool_call.call_id.startswith("ollama-")

        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[
                    AgentMessage(
                        role="assistant",
                        content="Checking",
                        tool_calls=[
                            ToolCall(name="lookup_weather", call_id=tool_call.call_id, arguments={"city": "Paris"})
                        ],
                        provider_replay=usage.provider_replay,
                    ),
                    AgentMessage(
                        role="tool",
                        tool_results=[ToolResult(call_id=tool_call.call_id, name="", content={"ok": True})],
                    ),
                ],
                tools=[],
            )
        )

    assert seen[0]["think"] == "medium"
    assert seen[1]["messages"][0]["thinking"] == "Need weather"
    assert seen[1]["messages"][1] == {"role": "tool", "tool_name": "lookup_weather", "content": '{"ok":true}'}

    async with _mock_client(lambda _: httpx2.Response(200, content=b'{"x":"' + b"a" * 200 + b'"}\n')) as http_client:
        bounded = OllamaProvider("qwen3", client=http_client, max_frame_bytes=64)
        with pytest.raises(ProviderStreamError, match="size limit"):
            await _collect(bounded.stream_turn(system_instruction=None, messages=[], tools=[]))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        (b'{"error":"boom"}\n', "stream error"),
        (b"[1]\n", "stream error"),
        (b'{"message":{"content":"hi"}}\n', "without a done frame"),
        (
            b'{"message":{"tool_calls":[{"function":{"name":"x","arguments":{}}}]},"done":true,"done_reason":"length"}\n',
            "did not complete",
        ),
        (
            b'{"message":{"tool_calls":[{"id":"a","function":{"name":"x","arguments":{}}},{"id":"a","function":{"name":"y","arguments":{}}}]}}\n{"done":true}\n',
            "duplicate tool call IDs",
        ),
        (
            b'{"message":{"tool_calls":[{"function":{"name":"x","arguments":"{}"}}]}}\n{"done":true}\n',
            "invalid tool call",
        ),
    ],
)
async def test_ollama_stream_errors(body: bytes, pattern: str) -> None:
    async with _mock_client(lambda _: httpx2.Response(200, content=body)) as http_client:
        provider = OllamaProvider("qwen3", client=http_client)
        with pytest.raises(ProviderStreamError, match=pattern):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


@pytest.mark.anyio
async def test_bedrock_converse_stream_sigv4_redacted_and_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    part_a = base64.b64encode(b"abc").decode("ascii")
    part_b = base64.b64encode(b"def").decode("ascii")
    stream_bytes = b"".join(
        [
            _bedrock_event("messageStart", {"role": "assistant"}),
            _bedrock_event(
                "contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "think"}}}
            ),
            _bedrock_event(
                "contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig"}}}
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event(
                "contentBlockDelta",
                {"contentBlockIndex": 1, "delta": {"reasoningContent": {"redactedContent": part_a}}},
            ),
            _bedrock_event(
                "contentBlockDelta",
                {"contentBlockIndex": 1, "delta": {"reasoningContent": {"redactedContent": part_b}}},
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 1}),
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 2, "delta": {"text": "Hi"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 2}),
            _bedrock_event(
                "contentBlockStart",
                {"contentBlockIndex": 3, "start": {"toolUse": {"toolUseId": "t1", "name": "lookup_weather"}}},
            ),
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 3, "delta": {"toolUse": {"input": '{"city":'}}}),
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 3, "delta": {"toolUse": {"input": '"Berlin"}'}}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 3}),
            _bedrock_event("messageStop", {"stopReason": "tool_use"}),
            _bedrock_event("metadata", {"usage": {"inputTokens": 5, "outputTokens": 3, "cacheReadInputTokens": 1}}),
        ]
    )
    seen_headers: list[httpx2.Headers] = []
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers)
        seen_bodies.append(decode_json(request.content))
        return httpx2.Response(
            200,
            headers={"content-type": "application/vnd.amazon.eventstream"},
            stream=_ChunkedByteStream([stream_bytes[:50], stream_bytes[50:190], stream_bytes[190:]]),
        )

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider(
            "anthropic.claude-3-5-sonnet-20240620-v1:0",
            region="us-east-1",
            max_tokens=512,
            access_key_id="AKIDEXAMPLE",
            secret_access_key="secret",
            client=http_client,
            replay_scope="br",
        )
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Be helpful",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[_weather_tool],
            )
        )
        assert seen_headers[0]["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
        assert "x-amz-date" in seen_headers[0]
        assert seen_bodies[0]["inferenceConfig"] == {"maxTokens": 512}

        usage = next(d for d in deltas if d.event_type == "usage")
        assert usage.prompt_tokens == 5
        assert usage.completion_tokens == 3
        assert usage.cached_input_tokens == 1
        assert usage.provider_replay is not None
        content = usage.provider_replay.state["content"]
        assert content[0]["reasoningContent"]["reasoningText"]["signature"] == "sig"
        assert content[1]["reasoningContent"]["redactedContent"] == base64.b64encode(b"abcdef").decode("ascii")
        assert content[3]["toolUse"]["input"] == {"city": "Berlin"}
        assert [d.text for d in deltas if d.event_type == "delta"] == ["Hi"]
        assert [d.arguments for d in deltas if d.event_type == "tool_call"] == [{"city": "Berlin"}]

        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[
                    AgentMessage(role="assistant", content="Hi", provider_replay=usage.provider_replay),
                    AgentMessage(
                        role="tool",
                        tool_results=[ToolResult(call_id="t1", name="lookup_weather", content={"temp": 18})],
                    ),
                ],
                tools=[],
            )
        )
    assert seen_bodies[1]["messages"][0]["content"][0]["reasoningContent"]["reasoningText"]["signature"] == "sig"
    assert seen_bodies[1]["messages"][1]["content"][0]["toolResult"]["toolUseId"] == "t1"

    async with _mock_client(
        lambda _: httpx2.Response(
            400,
            headers={"x-amzn-errortype": "ThrottlingException:http://internal"},
            content=b"{}",
        )
    ) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
        assert exc_info.value.status_code == 429

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "env-bearer")
    untrusted_provider = BedrockProvider("m", region="us-east-1", endpoint_url="https://evil.example.com")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    with pytest.raises(ValueError, match="AWS credentials"):
        await untrusted_provider._auth()


@pytest.mark.anyio
async def test_bedrock_optional_botocore_chain_and_stream_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    fake_frozen = types.SimpleNamespace(access_key="BC_KEY", secret_key="BC_SECRET", token="BC_TOK")
    fake_creds = types.SimpleNamespace(get_frozen_credentials=lambda: fake_frozen)
    fake_session_obj = types.SimpleNamespace(get_credentials=lambda: fake_creds)
    fake_botocore = types.ModuleType("botocore")
    fake_botocore_session = types.ModuleType("botocore.session")
    fake_botocore_session.get_session = lambda: fake_session_obj  # type: ignore[attr-defined]

    saved = {name: sys.modules.get(name) for name in ("botocore", "botocore.session")}
    sys.modules["botocore"] = fake_botocore
    sys.modules["botocore.session"] = fake_botocore_session
    try:
        provider = BedrockProvider("m", region="us-west-2")
        headers, signer = await provider._auth()
        assert headers == {}
        assert signer is not None
        assert signer.access_key_id == "BC_KEY"
        assert signer.session_token == "BC_TOK"
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    unsigned = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "x"}}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, content=unsigned)) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        with pytest.raises(ProviderStreamError, match="unsigned reasoning"):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))

    throttled = _bedrock_exception("throttlingException", {"message": "slow"})
    async with _mock_client(lambda _: httpx2.Response(200, content=throttled)) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
        assert exc_info.value.status_code == 429

    no_metadata = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "ok"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, content=no_metadata)) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
        assert [d.text for d in deltas if d.event_type == "delta"] == ["ok"]
        usage = next(d for d in deltas if d.event_type == "usage")
        assert usage.prompt_tokens is None


def test_bedrock_config_validation() -> None:
    with pytest.raises(ValueError, match="one Bedrock credential source"):
        BedrockProvider("m", region="us-east-1", api_key="k", access_key_id="a", secret_access_key="s")
    with pytest.raises(ValueError, match="both an access key ID"):
        BedrockProvider("m", region="us-east-1", access_key_id="a")
    with pytest.raises(ValueError, match="max_tokens"):
        BedrockProvider("m", region="us-east-1", api_key="k", max_tokens=0)


def test_provider_replay_struct_round_trip() -> None:
    msg = AgentMessage(
        role="assistant",
        content="hi",
        provider_replay=ProviderReplay(
            provider_key="anthropic:https://api.anthropic.com/v1/messages:",
            model="claude-x",
            state={"content": [{"type": "text", "text": "hi"}]},
        ),
    )
    decoded = decode_json(encode_json(msg), target_type=AgentMessage)
    assert decoded == msg


def test_eventstream_decoder_raises_frame_error_after_valid_frame_in_same_chunk() -> None:
    valid = _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "ok"}})
    corrupt = bytearray(valid)
    corrupt[8] ^= 0xFF
    decoder = EventStreamDecoder(1_048_576)
    with pytest.raises(EventStreamFrameError):
        decoder.feed(valid + bytes(corrupt))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("%%20", b"% "),
        ("%+a", b"%+a"),
        ("% 1", b"% 1"),
        ("%2F%20", b"/ "),
    ],
)
def test_sigv4_percent_decode_edge_cases(raw: str, expected: bytes) -> None:
    assert _percent_decode(raw) == expected


@pytest.mark.anyio
async def test_provider_transport_streaming_timeout_and_sigv4_header_precedence() -> None:
    transport = ProviderTransport()
    try:
        client = transport._ensure_client()
        assert client.timeout.read == 300.0
    finally:
        await transport.aclose()

    custom = ProviderTransport(timeout=httpx2.Timeout(connect=2.0, read=45.0, write=10.0, pool=2.0))
    try:
        assert custom._ensure_client().timeout.read == 45.0
    finally:
        await custom.aclose()

    creds = SigV4Credentials(
        service="bedrock",
        region="us-east-1",
        access_key_id="AKID",
        secret_access_key="SECRET",
    )
    merged = ProviderTransport._prepare_headers(
        "https://bedrock-runtime.us-east-1.amazonaws.com/model/m/converse-stream",
        {"Content-Type": "text/plain", "X-Custom": "ok"},
        b"{}",
        "bedrock_eventstream",
        creds,
    )
    assert merged["content-type"] == "application/json"
    assert "Content-Type" not in merged
    assert merged["X-Custom"] == "ok"


@pytest.mark.anyio
async def test_anthropic_zero_arg_tool_null_usage_and_stream_guards() -> None:
    payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":100,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"ping","input":{}}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":""}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"input_tokens":null,"output_tokens":43}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )
    sse_headers = {"content-type": "text/event-stream"}
    async with _mock_client(lambda _: httpx2.Response(200, headers=sse_headers, content=payload)) as http_client:
        provider = AnthropicProvider("claude-x", api_key="k", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 100
    assert usage.completion_tokens == 43
    calls = [d for d in deltas if d.event_type == "tool_call"]
    assert len(calls) == 1
    assert calls[0].arguments == {}

    dup_payload = _sse_bytes(
        [
            ("message_start", '{"type":"message_start","message":{"model":"claude-x"}}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"ping","input":{}}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu_1","name":"ping","input":{}}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":1}'),
            ("message_delta", '{"type":"message_delta","delta":{"stop_reason":"tool_use"}}'),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, headers=sse_headers, content=dup_payload)) as http_client:
        provider = AnthropicProvider("claude-x", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match="duplicate tool call IDs"):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))

    bad_kind = _sse_bytes(
        [
            ("message_start", '{"type":"message_start","message":{"model":"claude-x"}}'),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"ping","input":{}}}',
            ),
            (
                "content_block_delta",
                '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"wrong"}}',
            ),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, headers=sse_headers, content=bad_kind)) as http_client:
        provider = AnthropicProvider("claude-x", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match="non-text block"):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "is_error", "expected"),
    [
        ({"temp": 18}, False, {"toolUseId": "t1", "content": [{"json": {"temp": 18}}]}),
        ("pong", False, {"toolUseId": "t1", "content": [{"text": "pong"}]}),
        ("", False, {"toolUseId": "t1", "content": [{"json": {"result": ""}}]}),
        ([1, 2], False, {"toolUseId": "t1", "content": [{"json": {"result": [1, 2]}}]}),
        (42, False, {"toolUseId": "t1", "content": [{"json": {"result": 42}}]}),
        (None, False, {"toolUseId": "t1", "content": [{"json": {"result": None}}]}),
        ("boom", True, {"toolUseId": "t1", "status": "error", "content": [{"json": {"error": "boom"}}]}),
    ],
)
async def test_bedrock_tool_result_transcript_shapes(
    content: Any,
    is_error: bool,
    expected: dict[str, Any],
) -> None:
    provider = BedrockProvider("m", region="us-east-1", api_key="tok")
    messages = [
        AgentMessage(
            role="tool",
            tool_results=[ToolResult(call_id="t1", name="fn", content=content, is_error=is_error)],
        )
    ]
    transcript = provider._transcript(messages)
    assert transcript[0]["content"][0]["toolResult"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "untrusted_url",
    [
        "https://evil.example.com",
        "https://attacker.execute-api.us-east-1.amazonaws.com",
        "https://bedrock-runtime.eu-west-1.amazonaws.com",
        "http://bedrock-runtime.us-east-1.amazonaws.com",
    ],
)
async def test_bedrock_blocks_ambient_credentials_for_untrusted_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    untrusted_url: str,
) -> None:
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "env-bearer")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAENV")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRETENV")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "TOKENV")
    provider = BedrockProvider("m", region="us-east-1", endpoint_url=untrusted_url)
    with pytest.raises(ValueError, match="AWS credentials"):
        await provider._auth()


@pytest.mark.anyio
async def test_bedrock_zero_arg_tool_replay_key_and_stream_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    from_env = BedrockProvider("m", api_key="tok")
    explicit = BedrockProvider("m", region="us-east-1", api_key="tok")
    with_slash = BedrockProvider(
        "m",
        region="us-east-1",
        endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com/",
        api_key="tok",
    )
    assert from_env.replay_key == explicit.replay_key == with_slash.replay_key

    empty_key = BedrockProvider("m", region="us-east-1", api_key="")
    with pytest.raises(ValueError, match="empty"):
        await empty_key._auth()

    with pytest.raises(ValueError, match="call ID"):
        explicit._transcript([AgentMessage(role="tool", tool_results=[ToolResult(call_id="", name="fn", content={})])])

    zero_arg = b"".join(
        [
            _bedrock_event(
                "contentBlockStart", {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "ping"}}}
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event(
                "contentBlockDelta",
                {"contentBlockIndex": 1, "delta": {"reasoningContent": {"text": "r", "signature": "sig"}}},
            ),
            _bedrock_event(
                "contentBlockDelta", {"contentBlockIndex": 1, "delta": {"reasoningContent": {"signature": ""}}}
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 1}),
            _bedrock_event("messageStop", {"stopReason": "tool_use"}),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, content=zero_arg)) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
    assert [d.arguments for d in deltas if d.event_type == "tool_call"] == [{}]

    dup_tool = b"".join(
        [
            _bedrock_event(
                "contentBlockStart", {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "ping"}}}
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event(
                "contentBlockStart", {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": "t1", "name": "ping"}}}
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 1}),
            _bedrock_event("messageStop", {"stopReason": "tool_use"}),
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, content=dup_tool)) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="tok", client=http_client)
        with pytest.raises(ProviderStreamError, match="duplicate tool call IDs"):
            await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))


@pytest.mark.anyio
async def test_chat_refusal_parts_and_responses_duplicate_call_id() -> None:
    chat_sse = _sse_bytes(
        [
            (
                None,
                '{"choices":[{"delta":{"content":[{"type":"refusal","refusal":"Cannot comply"},{"type":"text","text":""}]}}],"usage":{"prompt_tokens":10,"completion_tokens":2}}',
            ),
            (
                None,
                '{"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":null,"completion_tokens":5}}',
            ),
            (None, "[DONE]"),
        ]
    )
    sse_headers = {"content-type": "text/event-stream"}
    async with _mock_client(lambda _: httpx2.Response(200, headers=sse_headers, content=chat_sse)) as http_client:
        provider = OpenAICompatibleProvider("gpt-4o", api_key="k", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=[], tools=[]))
    assert [d.text for d in deltas if d.event_type == "delta"] == ["Cannot comply"]
    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 5

    dup_resp = _sse_bytes(
        [
            (
                "response.completed",
                '{"type":"response.completed","response":{"status":"completed","output":[{"type":"function_call","call_id":"c1","name":"ping","arguments":"{}"},{"type":"function_call","call_id":"c1","name":"ping","arguments":"{}"}]}}',
            )
        ]
    )
    async with _mock_client(lambda _: httpx2.Response(200, headers=sse_headers, content=dup_resp)) as http_client:
        resp_provider = OpenAIProvider("gpt-4.1", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match="duplicate tool call IDs"):
            await _collect(resp_provider.stream_turn(system_instruction=None, messages=[], tools=[]))

    empty_confirmed = _sse_bytes(
        [
            ("response.output_text.delta", '{"type":"response.output_text.delta","delta":"hello"}'),
            (
                "response.completed",
                '{"type":"response.completed","response":{"status":"completed","output":[]}}',
            ),
        ]
    )
    async with _mock_client(
        lambda _: httpx2.Response(200, headers=sse_headers, content=empty_confirmed)
    ) as http_client:
        resp_provider_empty = OpenAIProvider("gpt-4.1", api_key="k", client=http_client)
        with pytest.raises(ProviderStreamError, match="terminal text differs"):
            await _collect(resp_provider_empty.stream_turn(system_instruction=None, messages=[], tools=[]))


class _StructuredWeatherReport(msgspec.Struct):
    """Structured weather report schema for GoogleProvider tests."""

    city: str
    """City name."""
    condition: str
    """Observed weather condition."""


def test_google_provider_defaults_capabilities_and_zero_sdk_import() -> None:
    saved_genai = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod == "google.genai" or mod.startswith("google.genai.")
    }
    for mod in saved_genai:
        sys.modules.pop(mod, None)
    try:
        provider = GoogleProvider(api_key="test-token-placeholder")
        assert provider.model == "gemini-4-hydrogen"
        assert provider.provider_name == "gcp.gemini"
        assert provider.supports_generation_options is True
        assert provider.capabilities == ModelCapabilities(
            structured_output=True,
            prompt_caching=True,
            multimodal=True,
            thinking=True,
            service_tiers=("flex", "standard", "priority", "deferred"),
        )
        vertex_provider = GoogleProvider(vertexai=True, project="proj-1", location="global")
        assert vertex_provider.provider_name == "gcp.vertex_ai"
        assert "google.genai" not in sys.modules
    finally:
        sys.modules.update(saved_genai)


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"service_tier": "batch"}, "service_tier"),
        ({"thinking_budget": -1}, "thinking_budget"),
        ({"thinking_budget": True}, "thinking_budget"),
    ],
)
def test_google_provider_init_validation(kwargs: dict[str, Any], pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        GoogleProvider(**kwargs)


@pytest.mark.parametrize(
    ("gemini_env", "google_env", "api_key", "base_url", "expected_key", "expected_url"),
    [
        (
            "gem-token-placeholder",
            "goog-token-placeholder",
            None,
            None,
            "gem-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse",
        ),
        (
            None,
            "goog-token-placeholder",
            None,
            None,
            "goog-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse",
        ),
        (
            "gem-token-placeholder",
            None,
            "explicit-token-placeholder",
            None,
            "explicit-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse",
        ),
        (
            "gem-token-placeholder",
            "goog-token-placeholder",
            None,
            "https://custom-proxy.example.test/",
            None,
            "https://custom-proxy.example.test/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse",
        ),
    ],
)
def test_google_provider_developer_env_gating_and_urls(
    monkeypatch: pytest.MonkeyPatch,
    gemini_env: str | None,
    google_env: str | None,
    api_key: str | None,
    base_url: str | None,
    expected_key: str | None,
    expected_url: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    if gemini_env is not None:
        monkeypatch.setenv("GEMINI_API_KEY", gemini_env)
    if google_env is not None:
        monkeypatch.setenv("GOOGLE_API_KEY", google_env)

    provider = GoogleProvider(api_key=api_key, base_url=base_url)
    assert provider.api_key == expected_key
    assert provider.url == expected_url


@pytest.mark.parametrize(
    ("location", "expected_base"),
    [
        ("global", "https://aiplatform.googleapis.com"),
        ("us", "https://aiplatform.us.rep.googleapis.com"),
        ("eu", "https://aiplatform.eu.rep.googleapis.com"),
        ("us-central1", "https://us-central1-aiplatform.googleapis.com"),
    ],
)
def test_google_provider_vertex_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    expected_base: str,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-env")
    provider = GoogleProvider("gemini-4-hydrogen", vertexai=True, location=location)
    assert provider.url == (
        f"{expected_base}/v1/projects/proj-env/locations/{location}/publishers/google/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"
    )


@pytest.mark.anyio
async def test_google_provider_developer_streaming_thought_signature_replay_and_runtime() -> None:
    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    turn1_sse = _sse_bytes(
        [
            (
                None,
                encode_json(
                    {
                        "modelVersion": "gemini-4-hydrogen-001",
                        "candidates": [
                            {"content": {"role": "model", "parts": [{"thought": True, "text": "Checking "}]}}
                        ],
                    }
                ).decode("utf-8"),
            ),
            (
                None,
                encode_json(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"thought": True, "text": "weather."},
                                        {
                                            "functionCall": {
                                                "id": "fc-1",
                                                "name": "lookup_weather",
                                                "args": {"city": "Paris"},
                                            },
                                            "thoughtSignature": "sig-opaque-123",
                                        },
                                    ],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 14,
                            "candidatesTokenCount": 6,
                            "thoughtsTokenCount": 5,
                            "cachedContentTokenCount": 4,
                        },
                    }
                ).decode("utf-8"),
            ),
        ]
    )
    turn2_sse = _sse_bytes(
        [
            (
                None,
                encode_json(
                    {
                        "modelVersion": "gemini-4-hydrogen-001",
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "Sunny in Paris."}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 24,
                            "candidatesTokenCount": 4,
                            "cachedContentTokenCount": 4,
                        },
                    }
                ).decode("utf-8"),
            )
        ]
    )
    streams = [turn1_sse, turn2_sse]

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured_requests.append((str(request.url), dict(request.headers), decode_json(request.content)))
        body = streams.pop(0)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedByteStream([body[:48], body[48:]]),
        )

    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(
            api_key="test-token-placeholder",
            include_thoughts=True,
            client=http_client,
            replay_scope="google-test",
        )
        session_store = LitestarStoreSessionStore(MemoryStore())
        agent = Agent(name="assistant", instructions="Be concise.", tools=[_weather_tool], model=provider)
        runtime = AgentRuntime(agent, sessions=session_store)
        result = await runtime.run_turn(TurnRequest(user_message="Weather in Paris?", session_id="g1"))

    assert result.output == "Sunny in Paris."
    assert result.token_usage["prompt_tokens"] == 38
    assert result.token_usage["completion_tokens"] == 10
    assert result.token_usage["thought_tokens"] == 5
    assert result.token_usage["cached_input_tokens"] == 8

    assert captured_requests[0][0] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"
    )
    assert captured_requests[0][1]["x-goog-api-key"] == "test-token-placeholder"
    assert captured_requests[0][2]["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    assert captured_requests[0][2]["generationConfig"]["thinkingConfig"] == {"includeThoughts": True}

    replayed_model_parts = captured_requests[1][2]["contents"][1]["parts"]
    assert replayed_model_parts[0] == {"thought": True, "text": "Checking weather."}
    assert replayed_model_parts[1]["thoughtSignature"] == "sig-opaque-123"
    assert replayed_model_parts[1]["functionCall"]["id"] == "fc-1"

    tool_response_part = captured_requests[1][2]["contents"][2]["parts"][0]["functionResponse"]
    assert tool_response_part["id"] == "fc-1"
    assert tool_response_part["name"] == "lookup_weather"


@pytest.mark.anyio
async def test_google_provider_vertex_streaming_and_three_kwarg_compat() -> None:
    seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                encode_json(
                    {
                        "modelVersion": "gemini-4-neon",
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "Vertex answer."}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
                    }
                ).decode("utf-8"),
            )
        ]
    )

    async def fetch_token() -> str:
        return "vertex-token-placeholder"

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append((str(request.url), dict(request.headers), decode_json(request.content)))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(
            "gemini-4-neon",
            vertexai=True,
            project="proj-123",
            location="us-central1",
            token_provider=fetch_token,
            client=http_client,
        )
        deltas = await _collect(
            stream_turn_with_options(
                provider,
                system_instruction="Vertex system",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Vertex answer."]
    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.finish_reason == "STOP"
    assert usage.response_model == "gemini-4-neon"
    assert seen_requests[0][0] == (
        "https://us-central1-aiplatform.googleapis.com/v1/projects/proj-123/locations/us-central1/publishers/google/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )
    assert seen_requests[0][1]["authorization"] == "Bearer vertex-token-placeholder"


@pytest.mark.anyio
async def test_google_provider_multimodal_structured_output_cache_and_service_tier() -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                encode_json(
                    {
                        "modelVersion": "gemini-4-hydrogen",
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": '{"city":"Rome","condition":"clear"}'}],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 12,
                            "candidatesTokenCount": 7,
                            "cachedContentTokenCount": 6,
                        },
                    }
                ).decode("utf-8"),
            )
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    raw_image = b"\x89PNG\r\n"
    messages = [
        AgentMessage(
            role="user",
            parts=[
                ContentPart(type="text", text="Inspect"),
                ContentPart(type="bytes", data=raw_image, mime_type="image/png"),
                ContentPart(type="uri", uri="gs://bucket/chart.pdf", mime_type="application/pdf"),
            ],
        ),
        AgentMessage(
            role="assistant",
            tool_calls=[
                ToolCall(
                    name="lookup_weather",
                    call_id="local-call-1",
                    arguments={"city": "Rome"},
                    provider_metadata={"google": {"thought_signature": b"raw-sig"}},
                )
            ],
        ),
        AgentMessage(
            role="tool",
            tool_results=[ToolResult(call_id="local-call-1", name="lookup_weather", content={"temp": 22})],
        ),
    ]
    options = GenerationOptions(
        service_tier="priority",
        temperature=0.2,
        max_tokens=256,
        thinking_budget=512,
        thinking_level="HIGH",
        include_thoughts=True,
        cache_key="cachedContents/weather-cache",
        response_schema=_StructuredWeatherReport,
    )

    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=messages,
                tools=[],
                options=options,
            )
        )

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.cached_input_tokens == 6

    payload = captured[0]
    assert payload["serviceTier"] == "PRIORITY"
    assert payload["cachedContent"] == "cachedContents/weather-cache"
    assert payload["generationConfig"]["temperature"] == 0.2
    assert payload["generationConfig"]["maxOutputTokens"] == 256
    assert payload["generationConfig"]["responseMimeType"] == "application/json"
    assert payload["generationConfig"]["responseJsonSchema"]["type"] == "object"
    assert payload["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 512,
        "thinkingLevel": "HIGH",
        "includeThoughts": True,
    }

    user_parts = payload["contents"][0]["parts"]
    assert user_parts[0] == {"text": "Inspect"}
    assert user_parts[1] == {
        "inlineData": {
            "mimeType": "image/png",
            "data": base64.b64encode(raw_image).decode("ascii"),
        }
    }
    assert user_parts[2] == {"fileData": {"fileUri": "gs://bucket/chart.pdf", "mimeType": "application/pdf"}}

    model_call_part = payload["contents"][1]["parts"][0]
    assert model_call_part["thoughtSignature"] == base64.b64encode(b"raw-sig").decode("ascii")
    assert "id" not in model_call_part["functionCall"]
    tool_resp_part = payload["contents"][2]["parts"][0]["functionResponse"]
    assert "id" not in tool_resp_part


@pytest.mark.anyio
async def test_google_provider_interactions_api_deferred_and_get_interaction() -> None:
    seen_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = decode_json(request.content) if request.content else None
        seen_calls.append((request.method, str(request.url), body))
        if request.method == "POST":
            return httpx2.Response(
                200,
                content=encode_json(
                    {
                        "id": "inter-42",
                        "model": "gemini-4-hydrogen",
                        "status": "completed",
                        "outputs": [
                            {"type": "thought", "text": "Analyzing asynchronously."},
                            {"type": "text", "text": "Deferred output ready."},
                            {
                                "type": "function_call",
                                "id": "fc-deferred",
                                "name": "lookup_weather",
                                "arguments": {"city": "Tokyo"},
                            },
                        ],
                        "usage": {
                            "total_input_tokens": 11,
                            "total_output_tokens": 9,
                            "total_thought_tokens": 3,
                            "total_cached_tokens": 2,
                        },
                    }
                ),
            )
        return httpx2.Response(
            200,
            content=encode_json({"id": "inter-42", "status": "completed", "outputs": [{"type": "text", "text": "ok"}]}),
        )

    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Run offline.",
                messages=[AgentMessage(role="user", content="Forecast for Tokyo")],
                tools=[_weather_tool],
                options=GenerationOptions(service_tier="deferred", stream=False),
            )
        )
        fetched = await provider.get_interaction("inter-42")

    assert [d.thought for d in deltas if d.event_type == "thought"] == ["Analyzing asynchronously."]
    assert [d.text for d in deltas if d.event_type == "delta"] == ["Deferred output ready."]
    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 11
    assert usage.completion_tokens == 9
    assert usage.thought_tokens == 3
    assert usage.cached_input_tokens == 2
    assert usage.finish_reason == "completed"
    assert usage.provider_replay is not None
    assert usage.provider_replay.state["interaction_id"] == "inter-42"
    calls = [d for d in deltas if d.event_type == "tool_call"]
    assert len(calls) == 1
    assert calls[0].call_id == "fc-deferred"
    assert calls[0].arguments == {"city": "Tokyo"}

    assert fetched["id"] == "inter-42"
    assert seen_calls[0][0] == "POST"
    assert seen_calls[0][1] == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert seen_calls[0][2] is not None
    assert seen_calls[0][2]["service_tier"] == "deferred"
    assert seen_calls[0][2]["background"] is False
    assert seen_calls[0][2]["input"][0]["type"] == "user_input"
    assert seen_calls[1][0] == "GET"
    assert seen_calls[1][1] == "https://generativelanguage.googleapis.com/v1beta/interactions/inter-42"


@pytest.mark.parametrize(
    ("init_tier", "options"),
    [
        ("deferred", None),
        (None, GenerationOptions(service_tier="deferred")),
        (None, GenerationOptions(service_tier="deferred", stream=True)),
        ("deferred", GenerationOptions(stream=True)),
    ],
)
@pytest.mark.anyio
async def test_google_provider_rejects_deferred_with_streaming_fail_fast(
    init_tier: Any,
    options: GenerationOptions | None,
) -> None:
    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return _sse_response(b"")

    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", service_tier=init_tier, client=http_client)
        with pytest.raises(ValueError, match="deferred"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                    options=options,
                )
            )
    assert called is False


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"api_key": None}, "API key"),
        ({"api_key": None, "base_url": "https://custom.example.test"}, "API key"),
        ({"vertexai": True, "project": None, "location": "global"}, "project and location"),
        ({"vertexai": True, "project": "proj-1", "location": None}, "project and location"),
        ({"vertexai": True, "base_url": "https://custom.example.test"}, "base_url is customized"),
    ],
)
@pytest.mark.anyio
async def test_google_provider_missing_credentials_or_vertex_config_raises_before_http(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    pattern: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    provider = GoogleProvider(**kwargs)
    with pytest.raises(ValueError, match=pattern):
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
            )
        )


@pytest.mark.anyio
async def test_google_provider_vertex_adc_token_and_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeCredentials:
        valid = False
        token = "adc-token-placeholder"

        def refresh(self, request: Any) -> None:
            self.valid = True

    fake_google: Any = types.ModuleType("google")
    fake_auth: Any = types.ModuleType("google.auth")
    fake_transport: Any = types.ModuleType("google.auth.transport")
    fake_requests: Any = types.ModuleType("google.auth.transport.requests")

    def fake_default(scopes: list[str] | None = None) -> tuple[_FakeCredentials, str]:
        return _FakeCredentials(), "proj-1"

    class _FakeRequest:
        pass

    fake_auth.default = fake_default
    fake_requests.Request = _FakeRequest
    fake_google.auth = fake_auth
    fake_auth.transport = fake_transport
    fake_transport.requests = fake_requests

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.auth", fake_auth)
    monkeypatch.setitem(sys.modules, "google.auth.transport", fake_transport)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", fake_requests)

    provider = GoogleProvider(vertexai=True, project="proj-1", location="global")
    headers = await provider._auth_headers()
    assert headers == {"Authorization": "Bearer adc-token-placeholder"}
    await provider.aclose()

    real_import = builtins.__import__

    def deny_google_auth(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "google.auth" or name.startswith("google.auth."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_google_auth)
    missing_auth_provider = GoogleProvider(vertexai=True, project="proj-1", location="global")
    with pytest.raises(MissingDependencyError, match="google-auth"):
        await _collect(
            missing_auth_provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
            )
        )


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504, 529])
@pytest.mark.anyio
async def test_google_provider_maps_http_errors_to_provider_http_error(status_code: int) -> None:
    async with _mock_client(
        lambda _: httpx2.Response(status_code, content=b'{"error":{"message":"unavailable"}}')
    ) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
        assert exc_info.value.status_code == status_code


@pytest.mark.parametrize(
    ("sse_events", "pattern", "expected_finish_reason"),
    [
        (
            [(None, '{"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}')],
            r"did not complete generation successfully$",
            None,
        ),
        (
            [(None, '{"candidates":[{"content":{"parts":[{"text":"blocked"}]},"finishReason":"SAFETY"}]}')],
            r"did not complete generation successfully \(finish_reason=SAFETY\)",
            "SAFETY",
        ),
        (
            [
                (
                    None,
                    '{"candidates":[{"content":{"parts":[{"functionCall":{"id":"dup","name":"ping","args":{}}},{"functionCall":{"id":"dup","name":"ping","args":{}}}]},"finishReason":"STOP"}]}',
                )
            ],
            "duplicate tool call IDs",
            None,
        ),
    ],
)
@pytest.mark.anyio
async def test_google_provider_stream_error_guards(
    sse_events: list[tuple[str | None, str]],
    pattern: str,
    expected_finish_reason: str | None,
) -> None:
    async with _mock_client(lambda _: _sse_response(_sse_bytes(sse_events))) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderStreamError, match=pattern) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.finish_reason == expected_finish_reason


@pytest.mark.parametrize("mode", ["stream", "unary", "deferred_candidates"])
@pytest.mark.anyio
async def test_google_provider_max_tokens_yields_usage_and_raises(mode: str) -> None:
    payload: dict[str, Any] = {
        "modelVersion": "gemini-4-hydrogen",
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "partial"},
                        {"functionCall": {"id": "call-1", "name": "ping", "args": {}}},
                    ],
                },
                "finishReason": "MAX_TOKENS",
            }
        ],
        "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12, "thoughtsTokenCount": 52},
    }
    if mode == "deferred_candidates":
        payload["status"] = "completed"

    def handler(_: httpx2.Request) -> httpx2.Response:
        if mode == "stream":
            return _sse_response(_sse_bytes([(None, encode_json(payload).decode("utf-8"))]))
        return httpx2.Response(200, headers={"content-type": "application/json"}, content=encode_json(payload))

    options = (
        GenerationOptions(service_tier="deferred", stream=False)
        if mode == "deferred_candidates"
        else GenerationOptions(stream=mode == "stream")
    )
    seen: list[ModelDelta] = []
    async with _mock_client(handler) as http_client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=http_client)
        stream = provider.stream_turn(
            system_instruction=None,
            messages=[AgentMessage(role="user", content="Hi")],
            tools=[],
            options=options,
        )
        with pytest.raises(ProviderStreamError) as exc_info:
            while (delta := await anext(stream, None)) is not None:
                seen.append(delta)

    assert "did not complete" in str(exc_info.value)
    assert "finish_reason=MAX_TOKENS" in str(exc_info.value)
    assert exc_info.value.finish_reason == "MAX_TOKENS"
    assert [item.event_type for item in seen] == ["delta", "usage"]
    assert seen[0].text == "partial"
    usage = seen[1]
    assert usage.prompt_tokens == 30
    assert usage.completion_tokens == 12
    assert usage.thought_tokens == 52
    assert usage.finish_reason == "MAX_TOKENS"
    assert usage.provider_replay is None


@pytest.mark.anyio
async def test_google_provider_aclose_client_ownership() -> None:
    async with GoogleProvider(api_key="test-token-placeholder") as owned_provider:
        owned_client = owned_provider._transport._ensure_client()
        initially_open = not owned_client.is_closed
        assert initially_open
    assert owned_client.is_closed
    assert owned_provider._transport._client is None

    external_client = _mock_client(lambda _: _sse_response(b""))
    try:
        async with GoogleProvider(api_key="test-token-placeholder", client=external_client) as borrowed_provider:
            assert borrowed_provider._transport._client is external_client
        assert not external_client.is_closed
    finally:
        await external_client.aclose()


@pytest.mark.parametrize(
    ("tier", "supported", "expected"),
    [
        (None, ("standard", "priority"), None),
        ("standard", ("standard", "priority"), "standard"),
        ("priority", ("standard", "priority"), "priority"),
    ],
)
def test_http_validate_service_tier_valid(
    tier: Any,
    supported: tuple[str, ...],
    expected: str | None,
) -> None:
    assert validate_service_tier(tier, supported, "AnthropicProvider") == expected


@pytest.mark.parametrize(
    ("tier", "supported"),
    [
        ("deferred", ("standard", "priority")),
        ("flex", ("standard", "priority")),
        ("invalid", ("standard", "priority")),
    ],
)
def test_http_validate_service_tier_rejects_unsupported(tier: Any, supported: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="service_tier"):
        validate_service_tier(tier, supported, "AnthropicProvider")


@pytest.mark.parametrize(
    ("schema_input", "expected_name", "expected_props"),
    [
        (_StructuredWeatherReport, "_StructuredWeatherReport", {"city", "condition"}),
        (
            {
                "$ref": "#/$defs/CityForecast",
                "$defs": {
                    "CityForecast": {
                        "title": "CityForecast",
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "high": {"type": "integer"}},
                        "required": ["city", "high"],
                    }
                },
            },
            "CityForecast",
            {"city", "high"},
        ),
        (
            {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]},
            "output",
            {"status"},
        ),
    ],
)
def test_http_normalize_output_schema(
    schema_input: Any,
    expected_name: str,
    expected_props: set[str],
) -> None:
    name, normalized = normalize_output_schema(schema_input)
    assert name == expected_name
    assert normalized["type"] == "object"
    assert set(normalized["properties"].keys()) == expected_props


def test_http_normalize_output_schema_rejects_non_object_and_dialect_includes_google() -> None:
    assert "google" in get_args(ProviderDialect)
    with pytest.raises(ValueError, match="JSON Schema"):
        normalize_output_schema(int)
    with pytest.raises(ValueError, match="empty"):
        normalize_output_schema({})


def test_anthropic_capabilities_and_three_kwarg_compat() -> None:
    provider = AnthropicProvider("claude-sonnet", api_key="test-token-placeholder")
    assert provider.supports_generation_options is True
    assert provider.capabilities == ModelCapabilities(
        structured_output=True,
        prompt_caching=True,
        multimodal=True,
        thinking=True,
        service_tiers=("standard", "priority"),
    )


@pytest.mark.anyio
async def test_anthropic_three_kwarg_stream_turn_and_default_system_string() -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":4,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"OK"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider("claude-x", api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(
            stream_turn_with_options(
                provider,
                system_instruction="Be concise.",
                messages=[AgentMessage(role="user", content="Ping")],
                tools=[],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["OK"]
    assert captured[0]["system"] == "Be concise."
    assert "service_tier" not in captured[0]


@pytest.mark.parametrize(
    ("init_tier", "options", "expected_wire_tier"),
    [
        ("priority", None, "auto"),
        ("standard", None, "standard_only"),
        (None, GenerationOptions(service_tier="priority"), "auto"),
        ("standard", GenerationOptions(service_tier="priority"), "auto"),
    ],
)
@pytest.mark.anyio
async def test_anthropic_service_tier_payload_mapping(
    init_tier: Any,
    options: GenerationOptions | None,
    expected_wire_tier: str,
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":2,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"Hi"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider(
            "claude-x",
            api_key="test-token-placeholder",
            service_tier=init_tier,
            client=http_client,
        )
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
                options=options,
            )
        )

    assert captured[0]["service_tier"] == expected_wire_tier


@pytest.mark.parametrize("bad_tier", ["deferred", "flex"])
@pytest.mark.anyio
async def test_anthropic_rejects_unsupported_service_tier_before_http(bad_tier: Any) -> None:
    with pytest.raises(ValueError, match="service_tier"):
        AnthropicProvider("claude-x", api_key="test-token-placeholder", service_tier=bad_tier)

    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return _sse_response(b"")

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider("claude-x", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ValueError, match="service_tier"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                    options=GenerationOptions(service_tier=bad_tier),
                )
            )
    assert called is False


@pytest.mark.parametrize(
    ("schema_input", "expected_required"),
    [
        (_StructuredWeatherReport, ["city", "condition"]),
        (
            {
                "$ref": "#/$defs/WeatherOut",
                "$defs": {
                    "WeatherOut": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "condition": {"type": "string"}},
                        "required": ["city", "condition"],
                    }
                },
            },
            ["city", "condition"],
        ),
    ],
)
@pytest.mark.anyio
async def test_anthropic_structured_output_merges_output_config(
    schema_input: Any,
    expected_required: list[str],
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":3,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"{\\"city\\":\\"Paris\\",\\"condition\\":\\"sunny\\"}"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider(
            "claude-x",
            api_key="test-token-placeholder",
            output_config={"effort": "high"},
            client=http_client,
        )
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Weather?")],
                tools=[],
                options=GenerationOptions(response_schema=schema_input, max_tokens=512, temperature=0.1),
            )
        )

    output_config = captured[0]["output_config"]
    assert output_config["effort"] == "high"
    assert output_config["format"]["type"] == "json_schema"
    assert output_config["format"]["schema"]["type"] == "object"
    assert output_config["format"]["schema"]["required"] == expected_required
    assert captured[0]["max_tokens"] == 512
    assert captured[0]["temperature"] == 0.1


@pytest.mark.parametrize(
    ("init_caching", "opt_caching", "expect_cached"),
    [
        (True, None, True),
        (False, True, True),
        (True, False, False),
        (False, None, False),
    ],
)
@pytest.mark.anyio
async def test_anthropic_prompt_caching_blocks_and_usage(
    init_caching: bool,
    opt_caching: bool | None,
    expect_cached: bool,
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":10,"output_tokens":1,"cache_read_input_tokens":6,"cache_creation_input_tokens":4}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"Cached"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    options = GenerationOptions(prompt_caching=opt_caching) if opt_caching is not None else None
    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider(
            "claude-x",
            api_key="test-token-placeholder",
            prompt_caching=init_caching,
            client=http_client,
        )
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Shared instructions.",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[_weather_tool, _forecast_tool],
                options=options,
            )
        )

    payload = captured[0]
    if expect_cached:
        assert payload["system"] == [
            {"type": "text", "text": "Shared instructions.", "cache_control": {"type": "ephemeral"}}
        ]
        assert "cache_control" not in payload["tools"][0]
        assert payload["tools"][1]["cache_control"] == {"type": "ephemeral"}
    else:
        assert payload["system"] == "Shared instructions."
        assert "cache_control" not in payload["tools"][0]
        assert "cache_control" not in payload["tools"][1]

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 20
    assert usage.cached_input_tokens == 6
    assert usage.cache_write_input_tokens == 4


@pytest.mark.anyio
async def test_anthropic_multimodal_parts_and_mime_guard() -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                "message_start",
                '{"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":15,"output_tokens":1}}}',
            ),
            (
                "content_block_start",
                '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"Reviewed"}}',
            ),
            ("content_block_stop", '{"type":"content_block_stop","index":0}'),
            (
                "message_delta",
                '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}',
            ),
            ("message_stop", '{"type":"message_stop"}'),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    raw_png = b"\x89PNG\r\n"
    raw_pdf = b"%PDF-1.7"
    messages = [
        AgentMessage(
            role="user",
            parts=[
                ContentPart(type="text", text="Inspect attachments"),
                ContentPart(type="bytes", data=raw_png, mime_type="image/png"),
                ContentPart(type="bytes", data=raw_pdf, mime_type="application/pdf"),
                ContentPart(type="uri", uri="https://example.test/photo.png", mime_type="image/png"),
                ContentPart(type="uri", uri="https://example.test/report.pdf", mime_type="application/pdf"),
            ],
        )
    ]

    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider("claude-x", api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=messages, tools=[]))

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Reviewed"]
    blocks = captured[0]["messages"][0]["content"]
    assert blocks == [
        {"type": "text", "text": "Inspect attachments"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(raw_png).decode("ascii")},
        },
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": base64.b64encode(raw_pdf).decode("ascii"),
            },
        },
        {"type": "image", "source": {"type": "url", "url": "https://example.test/photo.png"}},
        {"type": "document", "source": {"type": "url", "url": "https://example.test/report.pdf"}},
    ]

    bad_part = ContentPart(type="bytes", data=raw_png, mime_type="image/png")
    bad_part.mime_type = None
    async with _mock_client(handler) as http_client:
        provider = AnthropicProvider("claude-x", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ValueError, match="mime_type"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[bad_part])],
                    tools=[],
                )
            )


@pytest.mark.parametrize(
    ("status_code", "headers", "body", "expected_status", "expected_retry_after"),
    [
        (529, {"retry-after": "2.5"}, b'{"type":"error","error":{"type":"overloaded_error"}}', 529, 2.5),
        (529, {}, b"", 529, None),
        (500, {"retry-after": "4"}, b'{"type":"error","error":{"type":"overloaded_error"}}', 529, 4.0),
        (429, {"retry-after": "1.5"}, b'{"type":"error","error":{"type":"rate_limit_error"}}', 429, 1.5),
    ],
)
@pytest.mark.anyio
async def test_anthropic_http_529_and_retry_after_mapping(
    status_code: int,
    headers: dict[str, str],
    body: bytes,
    expected_status: int,
    expected_retry_after: float | None,
) -> None:
    async with _mock_client(lambda _: httpx2.Response(status_code, headers=headers, content=body)) as http_client:
        provider = AnthropicProvider("claude-x", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.status_code == expected_status
    assert exc_info.value.retry_after == expected_retry_after


@pytest.mark.anyio
async def test_anthropic_aclose_client_ownership() -> None:
    async with AnthropicProvider("claude-x", api_key="test-token-placeholder") as owned_provider:
        owned_client = owned_provider._transport._ensure_client()
        initially_open = not owned_client.is_closed
        assert initially_open
    assert owned_client.is_closed
    assert owned_provider._transport._client is None

    external_client = _mock_client(lambda _: _sse_response(b""))
    try:
        async with AnthropicProvider("claude-x", api_key="test-token-placeholder", client=external_client) as borrowed:
            assert borrowed._transport._client is external_client
        assert not external_client.is_closed
    finally:
        await external_client.aclose()


@pytest.mark.parametrize(
    "provider",
    [
        OpenAIProvider("gpt-5", api_key="test-token-placeholder"),
        AzureOpenAIProvider(
            "gpt-5-deploy",
            endpoint="https://contoso.openai.azure.com",
            api_key="test-token-placeholder",
        ),
    ],
)
def test_openai_and_azure_capabilities_and_options_flag(provider: Any) -> None:
    assert provider.supports_generation_options is True
    assert provider.capabilities == ModelCapabilities(
        structured_output=True,
        prompt_caching=True,
        multimodal=True,
        thinking=True,
        service_tiers=("flex", "standard", "priority"),
    )


@pytest.mark.parametrize(
    "provider_factory",
    [
        lambda http_client: OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client),
        lambda http_client: AzureOpenAIProvider(
            "gpt-5-deploy",
            endpoint="https://contoso.openai.azure.com",
            api_key="test-token-placeholder",
            client=http_client,
        ),
    ],
)
@pytest.mark.anyio
async def test_openai_and_azure_three_kwarg_stream_turn_compat(
    provider_factory: Callable[[httpx2.AsyncClient], OpenAIProvider],
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (None, '{"type":"response.output_text.delta","delta":"OK"}'),
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":4,"output_tokens":1},"output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}]}}',
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider = provider_factory(http_client)
        deltas = await _collect(
            stream_turn_with_options(
                provider,
                system_instruction="Be concise.",
                messages=[AgentMessage(role="user", content="Ping")],
                tools=[],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["OK"]
    assert captured[0]["input"] == [{"role": "user", "content": "Ping"}]
    assert "service_tier" not in captured[0]
    assert "prompt_cache_key" not in captured[0]
    assert "text" not in captured[0]


@pytest.mark.parametrize("use_azure", [False, True])
@pytest.mark.parametrize(
    ("init_tier", "options", "expected_wire_tier"),
    [
        ("flex", None, "flex"),
        ("standard", None, "default"),
        ("priority", None, "priority"),
        (None, GenerationOptions(service_tier="flex"), "flex"),
        (None, GenerationOptions(service_tier="standard"), "default"),
        (None, GenerationOptions(service_tier="priority"), "priority"),
        ("standard", GenerationOptions(service_tier="priority"), "priority"),
    ],
)
@pytest.mark.anyio
async def test_openai_and_azure_service_tier_payload_mapping(
    use_azure: bool,
    init_tier: Any,
    options: GenerationOptions | None,
    expected_wire_tier: str,
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":2,"output_tokens":1},"output":[]}}',
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider: OpenAIProvider = (
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                service_tier=init_tier,
                client=http_client,
            )
            if use_azure
            else OpenAIProvider(
                "gpt-5",
                api_key="test-token-placeholder",
                service_tier=init_tier,
                client=http_client,
            )
        )
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
                options=options,
            )
        )

    assert captured[0]["service_tier"] == expected_wire_tier


@pytest.mark.parametrize("use_azure", [False, True])
@pytest.mark.parametrize("bad_tier", ["deferred", "invalid"])
@pytest.mark.anyio
async def test_openai_and_azure_rejects_unsupported_service_tier_before_http(
    use_azure: bool,
    bad_tier: Any,
) -> None:
    with pytest.raises(ValueError, match="service_tier"):
        if use_azure:
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                service_tier=bad_tier,
            )
        else:
            OpenAIProvider("gpt-5", api_key="test-token-placeholder", service_tier=bad_tier)

    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return _sse_response(b"")

    async with _mock_client(handler) as http_client:
        provider: OpenAIProvider = (
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                client=http_client,
            )
            if use_azure
            else OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client)
        )
        with pytest.raises(ValueError, match="service_tier"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                    options=GenerationOptions(service_tier="deferred"),
                )
            )
    assert called is False


@pytest.mark.parametrize("use_azure", [False, True])
@pytest.mark.parametrize(
    ("schema_input", "expected_name", "expected_required"),
    [
        (_StructuredWeatherReport, "_StructuredWeatherReport", ["city", "condition"]),
        (
            {
                "$ref": "#/$defs/WeatherOut",
                "$defs": {
                    "WeatherOut": {
                        "title": "WeatherOut",
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "condition": {"type": "string"}},
                        "required": ["city", "condition"],
                    }
                },
            },
            "WeatherOut",
            ["city", "condition"],
        ),
    ],
)
@pytest.mark.anyio
async def test_openai_and_azure_structured_output_and_generation_options(
    use_azure: bool,
    schema_input: Any,
    expected_name: str,
    expected_required: list[str],
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":5,"output_tokens":3},"output":[{"type":"message","content":[{"type":"output_text","text":"{\\"city\\":\\"Paris\\",\\"condition\\":\\"sunny\\"}"}]}]}}',
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    async with _mock_client(handler) as http_client:
        provider: OpenAIProvider = (
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                reasoning={"summary": "concise"},
                client=http_client,
            )
            if use_azure
            else OpenAIProvider(
                "gpt-5",
                api_key="test-token-placeholder",
                reasoning={"summary": "concise"},
                client=http_client,
            )
        )
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Weather?")],
                tools=[],
                options=GenerationOptions(
                    response_schema=schema_input,
                    temperature=0.2,
                    max_tokens=256,
                    thinking_level="high",
                ),
            )
        )

    payload = captured[0]
    assert payload["text"] == {
        "format": {
            "type": "json_schema",
            "name": expected_name,
            "schema": payload["text"]["format"]["schema"],
            "strict": True,
        }
    }
    assert payload["text"]["format"]["schema"]["type"] == "object"
    assert payload["text"]["format"]["schema"]["required"] == expected_required
    assert payload["temperature"] == 0.2
    assert payload["max_output_tokens"] == 256
    assert payload["reasoning"] == {"summary": "concise", "effort": "high"}


@pytest.mark.parametrize("use_azure", [False, True])
@pytest.mark.parametrize(
    ("init_cache_key", "opt_cache_key", "expected_cache_key"),
    [
        ("init-cache-key", None, "init-cache-key"),
        (None, "turn-cache-key", "turn-cache-key"),
        ("init-cache-key", "turn-cache-key", "turn-cache-key"),
        (None, None, None),
    ],
)
@pytest.mark.anyio
async def test_openai_and_azure_prompt_cache_key_and_cached_tokens(
    use_azure: bool,
    init_cache_key: str | None,
    opt_cache_key: str | None,
    expected_cache_key: str | None,
) -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":18,"output_tokens":4,"input_tokens_details":{"cached_tokens":12}},"output":[{"type":"message","content":[{"type":"output_text","text":"Cached"}]}]}}',
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    options = GenerationOptions(cache_key=opt_cache_key) if opt_cache_key is not None else None
    async with _mock_client(handler) as http_client:
        provider: OpenAIProvider = (
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                prompt_cache_key=init_cache_key,
                client=http_client,
            )
            if use_azure
            else OpenAIProvider(
                "gpt-5",
                api_key="test-token-placeholder",
                prompt_cache_key=init_cache_key,
                client=http_client,
            )
        )
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Shared instructions.",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
                options=options,
            )
        )

    assert captured[0].get("prompt_cache_key") == expected_cache_key
    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 18
    assert usage.cached_input_tokens == 12


@pytest.mark.anyio
async def test_openai_responses_multimodal_parts_and_string_fallback() -> None:
    captured: list[dict[str, Any]] = []
    sse_payload = _sse_bytes(
        [
            (
                None,
                '{"type":"response.completed","response":{"status":"completed","model":"gpt-5","usage":{"input_tokens":12,"output_tokens":2},"output":[{"type":"message","content":[{"type":"output_text","text":"Done"}]}]}}',
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return _sse_response(sse_payload)

    raw_png = b"\x89PNG\r\n"
    messages = [
        AgentMessage(role="user", content="Plain string turn"),
        AgentMessage(
            role="user",
            parts=[
                ContentPart(type="text", text="Inspect images"),
                ContentPart(type="bytes", data=raw_png, mime_type="image/png"),
                ContentPart(type="uri", uri="https://example.test/photo.png", mime_type="image/png"),
            ],
        ),
        AgentMessage(
            role="user",
            content="Check attachment",
            parts=[ContentPart(type="uri", uri="https://example.test/diagram.webp")],
        ),
    ]

    async with _mock_client(handler) as http_client:
        provider = OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=messages, tools=[]))

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Done"]
    assert captured[0]["input"] == [
        {"role": "user", "content": "Plain string turn"},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Inspect images"},
                {
                    "type": "input_image",
                    "image_url": f"data:image/png;base64,{base64.b64encode(raw_png).decode('ascii')}",
                },
                {"type": "input_image", "image_url": "https://example.test/photo.png"},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Check attachment"},
                {"type": "input_image", "image_url": "https://example.test/diagram.webp"},
            ],
        },
    ]

    bad_part = ContentPart(type="bytes", data=raw_png, mime_type="image/png")
    bad_part.mime_type = None
    async with _mock_client(handler) as http_client:
        provider = OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ValueError, match="mime_type"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[bad_part])],
                    tools=[],
                )
            )


@pytest.mark.parametrize(
    ("status_code", "headers", "body", "expected_status", "expected_retry_after"),
    [
        (529, {"retry-after": "3.5"}, b'{"error":{"type":"overloaded_error"}}', 529, 3.5),
        (529, {}, b"", 529, None),
        (500, {"retry-after": "2"}, b'{"error":{"code":"overloaded","message":"busy"}}', 529, 2.0),
        (503, {}, b'{"error":{"type":"server_overloaded"}}', 529, None),
        (429, {"retry-after": "1.5"}, b'{"error":{"code":"rate_limit_exceeded"}}', 429, 1.5),
    ],
)
@pytest.mark.anyio
async def test_openai_http_529_and_retry_after_mapping(
    status_code: int,
    headers: dict[str, str],
    body: bytes,
    expected_status: int,
    expected_retry_after: float | None,
) -> None:
    async with _mock_client(lambda _: httpx2.Response(status_code, headers=headers, content=body)) as http_client:
        provider = OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.status_code == expected_status
    assert exc_info.value.retry_after == expected_retry_after


@pytest.mark.parametrize(
    ("event_payload", "expected_status"),
    [
        ('{"type":"error","code":"overloaded","message":"Overloaded"}', 529),
        ('{"type":"error","error":{"type":"overloaded_error"}}', 529),
        ('{"type":"error","status":529,"message":"Overloaded"}', 529),
        ('{"type":"error","code":"rate_limit_exceeded"}', 429),
    ],
)
@pytest.mark.anyio
async def test_openai_stream_overloaded_event_maps_to_provider_http_error(
    event_payload: str,
    expected_status: int,
) -> None:
    sse = _sse_bytes([(None, event_payload)])
    async with _mock_client(lambda _: _sse_response(sse)) as http_client:
        provider = OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.status_code == expected_status


@pytest.mark.parametrize("use_azure", [False, True])
@pytest.mark.anyio
async def test_openai_and_azure_aclose_client_ownership(use_azure: bool) -> None:
    async with (
        AzureOpenAIProvider(
            "gpt-5-deploy",
            endpoint="https://contoso.openai.azure.com",
            api_key="test-token-placeholder",
        )
        if use_azure
        else OpenAIProvider("gpt-5", api_key="test-token-placeholder")
    ) as owned_provider:
        owned_client = owned_provider._transport._ensure_client()
        initially_open = not owned_client.is_closed
        assert initially_open
    assert owned_client.is_closed
    assert owned_provider._transport._client is None

    external_client = _mock_client(lambda _: _sse_response(b""))
    try:
        async with (
            AzureOpenAIProvider(
                "gpt-5-deploy",
                endpoint="https://contoso.openai.azure.com",
                api_key="test-token-placeholder",
                client=external_client,
            )
            if use_azure
            else OpenAIProvider("gpt-5", api_key="test-token-placeholder", client=external_client)
        ) as borrowed:
            assert borrowed._transport._client is external_client
        assert not external_client.is_closed
    finally:
        await external_client.aclose()


def test_bedrock_capabilities_and_init_validation() -> None:
    provider = BedrockProvider(
        "anthropic.claude-3-5-sonnet-20240620-v1:0", region="us-east-1", api_key="test-token-placeholder"
    )
    assert provider.supports_generation_options is True
    assert provider.capabilities == ModelCapabilities(
        structured_output=True,
        prompt_caching=True,
        multimodal=True,
        thinking=True,
        service_tiers=("flex", "standard", "priority"),
    )
    with pytest.raises(TypeError, match="prompt_caching"):
        BedrockProvider(
            "m",
            region="us-east-1",
            api_key="test-token-placeholder",
            prompt_caching=cast("Any", "yes"),
        )
    with pytest.raises(ValueError, match="service_tier"):
        BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", service_tier="deferred")


@pytest.mark.anyio
async def test_bedrock_three_kwarg_stream_turn_and_default_payload() -> None:
    captured: list[dict[str, Any]] = []
    stream_bytes = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "OK"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
            _bedrock_event("metadata", {"usage": {"inputTokens": 4, "outputTokens": 2}}),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(
            200, headers={"content-type": "application/vnd.amazon.eventstream"}, content=stream_bytes
        )

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(
            stream_turn_with_options(
                provider,
                system_instruction="Be concise.",
                messages=[AgentMessage(role="user", content="Ping")],
                tools=[_weather_tool],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["OK"]
    payload = captured[0]
    assert payload["system"] == [{"text": "Be concise."}]
    assert len(payload["toolConfig"]["tools"]) == 1
    assert "cachePoint" not in payload["toolConfig"]["tools"][0]
    assert "serviceTier" not in payload
    assert "outputConfig" not in payload
    assert "inferenceConfig" not in payload


@pytest.mark.parametrize(
    ("init_tier", "options", "expected_wire_tier"),
    [
        ("flex", None, "flex"),
        ("standard", None, "default"),
        ("priority", None, "priority"),
        (None, GenerationOptions(service_tier="priority"), "priority"),
        ("standard", GenerationOptions(service_tier="flex"), "flex"),
    ],
)
@pytest.mark.anyio
async def test_bedrock_service_tier_payload_mapping(
    init_tier: Any,
    options: GenerationOptions | None,
    expected_wire_tier: str,
) -> None:
    captured: list[dict[str, Any]] = []
    stream_bytes = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Hi"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
            _bedrock_event("metadata", {"usage": {"inputTokens": 2, "outputTokens": 1}}),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=stream_bytes)

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider(
            "m",
            region="us-east-1",
            api_key="test-token-placeholder",
            service_tier=init_tier,
            client=http_client,
        )
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
                options=options,
            )
        )

    assert captured[0]["serviceTier"] == {"type": expected_wire_tier}


@pytest.mark.parametrize("bad_tier", ["deferred", "unknown"])
@pytest.mark.anyio
async def test_bedrock_rejects_unsupported_service_tier_before_sigv4_or_http(bad_tier: Any) -> None:
    with pytest.raises(ValueError, match="service_tier"):
        BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", service_tier=bad_tier)

    cred_called = False
    http_called = False

    def spy_creds() -> AwsCredentials:
        nonlocal cred_called
        cred_called = True
        return AwsCredentials(access_key_id="AKIDTEST", secret_access_key="test-token-placeholder")

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal http_called
        http_called = True
        return httpx2.Response(200, content=b"")

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider(
            "m",
            region="us-east-1",
            credentials_provider=spy_creds,
            client=http_client,
        )
        with pytest.raises(ValueError, match="service_tier"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                    options=GenerationOptions(service_tier=bad_tier),
                )
            )
    assert cred_called is False
    assert http_called is False


@pytest.mark.parametrize(
    ("schema_input", "expected_name", "expected_required"),
    [
        (_StructuredWeatherReport, "_StructuredWeatherReport", ["city", "condition"]),
        (
            {
                "$ref": "#/$defs/WeatherOut",
                "$defs": {
                    "WeatherOut": {
                        "type": "object",
                        "title": "WeatherOut",
                        "properties": {"city": {"type": "string"}, "condition": {"type": "string"}},
                        "required": ["city", "condition"],
                    }
                },
            },
            "WeatherOut",
            ["city", "condition"],
        ),
    ],
)
@pytest.mark.anyio
async def test_bedrock_structured_output_and_inference_config(
    schema_input: Any,
    expected_name: str,
    expected_required: list[str],
) -> None:
    captured: list[dict[str, Any]] = []
    stream_bytes = b"".join(
        [
            _bedrock_event(
                "contentBlockDelta",
                {"contentBlockIndex": 0, "delta": {"text": '{"city":"Paris","condition":"sunny"}'}},
            ),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
            _bedrock_event("metadata", {"usage": {"inputTokens": 3, "outputTokens": 4}}),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=stream_bytes)

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Weather?")],
                tools=[],
                options=GenerationOptions(response_schema=schema_input, max_tokens=256, temperature=0.2),
            )
        )

    output_config = captured[0]["outputConfig"]
    text_format = output_config["textFormat"]
    assert text_format["type"] == "json_schema"
    json_schema_cfg = text_format["structure"]["jsonSchema"]
    assert json_schema_cfg["name"] == expected_name
    decoded_schema = decode_json(json_schema_cfg["schema"])
    assert decoded_schema["type"] == "object"
    assert decoded_schema["required"] == expected_required
    assert captured[0]["inferenceConfig"] == {"maxTokens": 256, "temperature": 0.2}


@pytest.mark.parametrize(
    ("init_caching", "opt_caching", "expect_cached"),
    [
        (True, None, True),
        (False, True, True),
        (True, False, False),
        (False, None, False),
    ],
)
@pytest.mark.anyio
async def test_bedrock_prompt_caching_cache_points_and_usage(
    init_caching: bool,
    opt_caching: bool | None,
    expect_cached: bool,
) -> None:
    captured: list[dict[str, Any]] = []
    stream_bytes = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Cached"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
            _bedrock_event(
                "metadata",
                {
                    "usage": {
                        "inputTokens": 10,
                        "outputTokens": 2,
                        "cacheReadInputTokens": 6,
                        "cacheWriteInputTokens": 4,
                    }
                },
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=stream_bytes)

    options = GenerationOptions(prompt_caching=opt_caching) if opt_caching is not None else None
    async with _mock_client(handler) as http_client:
        provider = BedrockProvider(
            "m",
            region="us-east-1",
            api_key="test-token-placeholder",
            prompt_caching=init_caching,
            client=http_client,
        )
        deltas = await _collect(
            provider.stream_turn(
                system_instruction="Shared instructions.",
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[_weather_tool, _forecast_tool],
                options=options,
            )
        )

    payload = captured[0]
    if expect_cached:
        assert payload["system"] == [{"text": "Shared instructions."}, {"cachePoint": {"type": "default"}}]
        assert len(payload["toolConfig"]["tools"]) == 3
        assert payload["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}
    else:
        assert payload["system"] == [{"text": "Shared instructions."}]
        assert len(payload["toolConfig"]["tools"]) == 2
        assert all("cachePoint" not in item for item in payload["toolConfig"]["tools"])

    usage = next(d for d in deltas if d.event_type == "usage")
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 2
    assert usage.cached_input_tokens == 6
    assert usage.cache_write_input_tokens == 4


@pytest.mark.anyio
async def test_bedrock_multimodal_parts_and_uri_guards() -> None:
    captured: list[dict[str, Any]] = []
    stream_bytes = b"".join(
        [
            _bedrock_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Reviewed"}}),
            _bedrock_event("contentBlockStop", {"contentBlockIndex": 0}),
            _bedrock_event("messageStop", {"stopReason": "end_turn"}),
            _bedrock_event("metadata", {"usage": {"inputTokens": 8, "outputTokens": 2}}),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=stream_bytes)

    raw_png = b"\x89PNG\r\n"
    raw_pdf = b"%PDF-1.7"
    messages = [
        AgentMessage(
            role="user",
            parts=[
                ContentPart(type="text", text="Inspect attachments"),
                ContentPart(type="bytes", data=raw_png, mime_type="image/png"),
                ContentPart(type="bytes", data=raw_pdf, mime_type="application/pdf", filename="report.pdf"),
                ContentPart(type="uri", uri="s3://my-bucket/photo.jpg"),
                ContentPart(type="uri", uri="s3://my-bucket/docs/summary.pdf", mime_type="application/pdf"),
            ],
        )
    ]

    async with _mock_client(handler) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=messages, tools=[]))

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Reviewed"]
    assert captured[0]["messages"][0]["content"] == [
        {"text": "Inspect attachments"},
        {"image": {"format": "png", "source": {"bytes": base64.b64encode(raw_png).decode("ascii")}}},
        {
            "document": {
                "format": "pdf",
                "name": "report.pdf",
                "source": {"bytes": base64.b64encode(raw_pdf).decode("ascii")},
            }
        },
        {"image": {"format": "jpeg", "source": {"s3Location": {"uri": "s3://my-bucket/photo.jpg"}}}},
        {
            "document": {
                "format": "pdf",
                "name": "summary.pdf",
                "source": {"s3Location": {"uri": "s3://my-bucket/docs/summary.pdf"}},
            }
        },
    ]

    bad_part = ContentPart(type="bytes", data=raw_png, mime_type="image/png")
    bad_part.mime_type = None
    async with _mock_client(handler) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ValueError, match="mime_type"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[bad_part])],
                    tools=[],
                )
            )


@pytest.mark.parametrize("bad_uri", ["https://example.com/a.png", "http://example.com/a.pdf", "file:///tmp/a.png"])
@pytest.mark.anyio
async def test_bedrock_rejects_non_s3_uri_parts(bad_uri: str) -> None:
    async with _mock_client(lambda _: httpx2.Response(200, content=b"")) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ValueError, match="s3://"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[ContentPart(type="uri", uri=bad_uri)])],
                    tools=[],
                )
            )


@pytest.mark.parametrize(
    ("status_code", "headers", "body", "expected_status", "expected_retry_after"),
    [
        (529, {"retry-after": "2.5"}, b"", 529, 2.5),
        (500, {"retry-after": "3"}, b"{}", 529, 3.0),
        (503, {}, b'{"__type":"com.amazon.coral.service#OverloadedException"}', 529, None),
        (200, {}, _bedrock_exception("overloadedException", {"message": "busy"}), 529, None),
    ],
)
@pytest.mark.anyio
async def test_bedrock_http_529_and_overloaded_exception_mapping(
    status_code: int,
    headers: dict[str, str],
    body: bytes,
    expected_status: int,
    expected_retry_after: float | None,
) -> None:
    resolved_headers = {"x-amzn-errortype": "OverloadedException", **headers} if status_code == 500 else headers
    async with _mock_client(
        lambda _: httpx2.Response(status_code, headers=resolved_headers, content=body)
    ) as http_client:
        provider = BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.status_code == expected_status
    assert exc_info.value.retry_after == expected_retry_after


@pytest.mark.anyio
async def test_bedrock_aclose_client_ownership() -> None:
    async with BedrockProvider("m", region="us-east-1", api_key="test-token-placeholder") as owned_provider:
        owned_client = owned_provider._transport._ensure_client()
        initially_open = not owned_client.is_closed
        assert initially_open
    assert owned_client.is_closed
    assert owned_provider._transport._client is None

    external_client = _mock_client(lambda _: httpx2.Response(200, content=b""))
    try:
        async with BedrockProvider(
            "m",
            region="us-east-1",
            api_key="test-token-placeholder",
            client=external_client,
        ) as borrowed:
            assert borrowed._transport._client is external_client
        assert not external_client.is_closed
    finally:
        await external_client.aclose()


def test_ollama_capabilities_and_three_kwarg_compat() -> None:
    provider = OllamaProvider("qwen3")
    assert provider.supports_generation_options is True
    assert provider.capabilities == ModelCapabilities(
        structured_output=True,
        prompt_caching=False,
        multimodal=True,
        thinking=True,
        service_tiers=("standard",),
    )


@pytest.mark.anyio
async def test_ollama_three_kwarg_stream_turn_and_default_payload() -> None:
    captured: list[dict[str, Any]] = []
    ndjson = (
        b'{"model":"qwen3","message":{"role":"assistant","content":"OK"}}\n'
        b'{"model":"qwen3","done":true,"done_reason":"stop","prompt_eval_count":3,"eval_count":1}\n'
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=ndjson)

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("qwen3", client=http_client)
        deltas = await _collect(
            stream_turn_with_options(
                provider,
                system_instruction="Be concise.",
                messages=[AgentMessage(role="user", content="Ping")],
                tools=[],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["OK"]
    payload = captured[0]
    assert "format" not in payload
    assert "options" not in payload
    assert "images" not in payload["messages"][1]


@pytest.mark.parametrize("bad_tier", ["flex", "priority", "deferred"])
@pytest.mark.anyio
async def test_ollama_rejects_unsupported_service_tier_before_http(bad_tier: Any) -> None:
    with pytest.raises(ValueError, match="service_tier"):
        OllamaProvider("qwen3", service_tier=bad_tier)

    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(200, content=b"")

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("qwen3", client=http_client)
        with pytest.raises(ValueError, match="service_tier"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                    options=GenerationOptions(service_tier=bad_tier),
                )
            )
    assert called is False


@pytest.mark.anyio
async def test_ollama_accepts_standard_service_tier() -> None:
    captured: list[dict[str, Any]] = []
    ndjson = (
        b'{"model":"qwen3","message":{"role":"assistant","content":"OK"}}\n'
        b'{"model":"qwen3","done":true,"done_reason":"stop","prompt_eval_count":2,"eval_count":1}\n'
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=ndjson)

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("qwen3", service_tier="standard", client=http_client)
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Hi")],
                tools=[],
                options=GenerationOptions(service_tier="standard"),
            )
        )
    assert "service_tier" not in captured[0]


@pytest.mark.parametrize(
    ("schema_input", "expected_required"),
    [
        (_StructuredWeatherReport, ["city", "condition"]),
        (
            {
                "$ref": "#/$defs/WeatherOut",
                "$defs": {
                    "WeatherOut": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "condition": {"type": "string"}},
                        "required": ["city", "condition"],
                    }
                },
            },
            ["city", "condition"],
        ),
    ],
)
@pytest.mark.anyio
async def test_ollama_structured_output_format_and_generation_options(
    schema_input: Any,
    expected_required: list[str],
) -> None:
    captured: list[dict[str, Any]] = []
    ndjson = (
        b'{"model":"qwen3","message":{"role":"assistant","content":"{\\"city\\":\\"Paris\\",\\"condition\\":\\"sunny\\"}"}}\n'
        b'{"model":"qwen3","done":true,"done_reason":"stop","prompt_eval_count":4,"eval_count":5}\n'
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=ndjson)

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("qwen3", client=http_client)
        await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content="Weather?")],
                tools=[],
                options=GenerationOptions(
                    response_schema=schema_input,
                    temperature=0.3,
                    max_tokens=128,
                    thinking_level="low",
                ),
            )
        )

    payload = captured[0]
    assert payload["format"]["type"] == "object"
    assert payload["format"]["required"] == expected_required
    assert payload["options"] == {"temperature": 0.3, "num_predict": 128}
    assert payload["think"] == "low"


@pytest.mark.anyio
async def test_ollama_multimodal_parts_and_mime_guard() -> None:
    captured: list[dict[str, Any]] = []
    ndjson = (
        b'{"model":"llava","message":{"role":"assistant","content":"Saw image"}}\n'
        b'{"model":"llava","done":true,"done_reason":"stop","prompt_eval_count":5,"eval_count":2}\n'
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=ndjson)

    raw_png = b"\x89PNG\r\n"
    encoded_png = base64.b64encode(raw_png).decode("ascii")
    messages = [
        AgentMessage(
            role="user",
            content="Header",
            parts=[
                ContentPart(type="bytes", data=raw_png, mime_type="image/png"),
            ],
        ),
        AgentMessage(
            role="user",
            parts=[
                ContentPart(type="text", text="Second turn"),
                ContentPart(type="bytes", data=raw_png, mime_type="image/png"),
            ],
        ),
    ]

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("llava", client=http_client)
        deltas = await _collect(provider.stream_turn(system_instruction=None, messages=messages, tools=[]))

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Saw image"]
    assert captured[0]["messages"] == [
        {"role": "user", "content": "Header", "images": [encoded_png]},
        {"role": "user", "content": "Second turn", "images": [encoded_png]},
    ]

    bad_part = ContentPart(type="bytes", data=raw_png, mime_type="image/png")
    bad_part.mime_type = None
    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("llava", client=http_client)
        with pytest.raises(ValueError, match="mime_type"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[bad_part])],
                    tools=[],
                )
            )


@pytest.mark.parametrize("bad_uri", ["https://example.test/image.png", "s3://bucket/image.png"])
@pytest.mark.anyio
async def test_ollama_rejects_uri_parts(bad_uri: str) -> None:
    async with _mock_client(lambda _: httpx2.Response(200, content=b"")) as http_client:
        provider = OllamaProvider("llava", client=http_client)
        with pytest.raises(ValueError, match="uri"):
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", parts=[ContentPart(type="uri", uri=bad_uri)])],
                    tools=[],
                )
            )


@pytest.mark.parametrize(
    ("headers", "expected_retry_after"),
    [
        ({"retry-after": "2.5"}, 2.5),
        ({}, None),
    ],
)
@pytest.mark.anyio
async def test_ollama_http_529_and_retry_after(
    headers: dict[str, str],
    expected_retry_after: float | None,
) -> None:
    async with _mock_client(lambda _: httpx2.Response(529, headers=headers, content=b"")) as http_client:
        provider = OllamaProvider("qwen3", client=http_client)
        with pytest.raises(ProviderHTTPError) as exc_info:
            await _collect(
                provider.stream_turn(
                    system_instruction=None,
                    messages=[AgentMessage(role="user", content="Hi")],
                    tools=[],
                )
            )
    assert exc_info.value.status_code == 529
    assert exc_info.value.retry_after == expected_retry_after


@pytest.mark.anyio
async def test_ollama_aclose_client_ownership() -> None:
    async with OllamaProvider("qwen3") as owned_provider:
        owned_client = owned_provider._transport._ensure_client()
        initially_open = not owned_client.is_closed
        assert initially_open
    assert owned_client.is_closed
    assert owned_provider._transport._client is None

    external_client = _mock_client(lambda _: httpx2.Response(200, content=b""))
    try:
        async with OllamaProvider("qwen3", client=external_client) as borrowed:
            assert borrowed._transport._client is external_client
        assert not external_client.is_closed
    finally:
        await external_client.aclose()


@pytest.mark.parametrize(
    ("content", "part_text", "with_image", "expected_content"),
    [
        ("Inspect this", "Inspect this", True, "Inspect this"),
        ("Header", "Inspect this", True, "Inspect this"),
        ("Same text", "Same text", False, "Same text"),
    ],
)
@pytest.mark.anyio
async def test_ollama_iter_parts_avoids_duplicate_text(
    content: str,
    part_text: str,
    with_image: bool,
    expected_content: str,
) -> None:
    captured: list[dict[str, Any]] = []
    ndjson = (
        b'{"model":"llava","message":{"role":"assistant","content":"Ok"}}\n'
        b'{"model":"llava","done":true,"done_reason":"stop","prompt_eval_count":3,"eval_count":1}\n'
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(decode_json(request.content))
        return httpx2.Response(200, content=ndjson)

    raw_png = b"\x89PNG\r\n"
    parts = [ContentPart(type="text", text=part_text)]
    if with_image:
        parts.append(ContentPart(type="bytes", data=raw_png, mime_type="image/png"))

    async with _mock_client(handler) as http_client:
        provider = OllamaProvider("llava", client=http_client)
        deltas = await _collect(
            provider.stream_turn(
                system_instruction=None,
                messages=[AgentMessage(role="user", content=content, parts=parts)],
                tools=[],
            )
        )

    assert [d.text for d in deltas if d.event_type == "delta"] == ["Ok"]
    expected_message: dict[str, Any] = {"role": "user", "content": expected_content}
    if with_image:
        expected_message["images"] = [base64.b64encode(raw_png).decode("ascii")]
    assert captured[0]["messages"] == [expected_message]


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["completed", "in_progress", "failed", "cancelled", "requires_action"])
async def test_google_deferred_turn_requires_terminal_steps(status: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=encode_json(
                {"status": status, "steps": [{"type": "model_output", "content": [{"type": "text", "text": "answer"}]}]}
            ),
        )

    async with _mock_client(handler) as client:
        provider = GoogleProvider(client=client, service_tier="deferred")
        stream = provider.stream_turn(
            system_instruction=None, messages=[], tools=[], options=GenerationOptions(stream=False)
        )
        if status == "completed":
            assert [item.text for item in await _collect(stream) if item.event_type == "delta"] == ["answer"]
        else:
            with pytest.raises(ProviderStreamError) as exc_info:
                await _collect(stream)
            assert exc_info.value.finish_reason == status

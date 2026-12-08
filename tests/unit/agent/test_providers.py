"""Unit tests for model provider adapters and codecs."""

import base64
import struct
import sys
import types
import zlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.agent.models import ModelClient, ModelDelta
from litestar_mcp.agent.providers import (
    AnthropicProvider,
    AwsCredentials,
    AzureOpenAIProvider,
    BedrockProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
    OpenRouterProvider,
    ProviderHTTPError,
    ProviderStreamError,
    WireHistoryMemo,
)
from litestar_mcp.agent.providers._eventstream import EventStreamDecoder, EventStreamFrameError
from litestar_mcp.agent.providers._http import ProviderTransport
from litestar_mcp.agent.providers._sigv4 import SigV4Credentials, _percent_decode, sign_sigv4_headers
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.sessions import LitestarStoreSessionStore
from litestar_mcp.agent.spec import Agent, AgentMessage, ProviderReplay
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
        AnthropicProvider("claude-sonnet", api_key="k"),
        OpenAIProvider("gpt-5", api_key="k"),
        AzureOpenAIProvider("dep", endpoint="https://example.openai.azure.com", api_key="k"),
        OpenAICompatibleProvider("gpt-4o", api_key="k"),
        OpenRouterProvider("anthropic/claude", api_key="k"),
        OllamaProvider("qwen3"),
        BedrockProvider("anthropic.claude-v2", region="us-east-1", api_key="k"),
    ],
)
def test_providers_satisfy_model_client_protocol(provider: Any) -> None:
    assert isinstance(provider, ModelClient)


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

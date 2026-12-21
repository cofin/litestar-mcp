"""Shared ``httpx2`` streaming transport and dialect abstractions for model providers."""

import math
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal, Protocol

import httpx2
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.agent.models import ModelDelta
from litestar_mcp.agent.providers._eventstream import EventStreamDecoder, EventStreamFrameError
from litestar_mcp.agent.providers._sigv4 import SigV4Credentials, sign_sigv4_headers
from litestar_mcp.agent.spec import ProviderReplay
from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.schema_builder import type_to_output_schema, unwrap_root_object_schema
from litestar_mcp.core.serialization import decode_json, encode_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection

    from litestar_mcp.agent.models import ServiceTier
    from litestar_mcp.agent.spec import AgentMessage

__all__ = (
    "DEFAULT_MAX_FRAME_BYTES",
    "DialectState",
    "ProviderDialect",
    "ProviderHTTPError",
    "ProviderStreamError",
    "ProviderStreamSummary",
    "ProviderToolCall",
    "ProviderTransport",
    "ProviderUsage",
    "collect_system_text",
    "decode_json_object",
    "non_negative_int",
    "normalize_output_schema",
    "validate_service_tier",
)

DEFAULT_MAX_FRAME_BYTES = 1_048_576
"""Default maximum size in bytes allowed for a single SSE event, NDJSON line, or binary frame."""
_MIN_FRAME_BYTES = 16
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 300
_HTTP_OVERLOADED = 529
_SCHEMA_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")

ProviderDialect = Literal[
    "openai_chat",
    "responses",
    "anthropic",
    "google",
    "ollama_ndjson",
    "bedrock_eventstream",
]


class ProviderHTTPError(LitestarMCPError):
    """Raised when a model provider responds with an unsuccessful HTTP status code."""

    status_code: "int"
    """HTTP status code returned or mapped by the model provider."""
    retry_after: "float | None"
    """Optional retry delay in seconds parsed from provider response headers."""

    def __init__(
        self,
        status_code: "int",
        message: "str | None" = None,
        *,
        retry_after: "float | None" = None,
    ) -> "None":
        """Initialize the error with the provider HTTP status code and optional retry hint."""
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(message or f"Model provider returned HTTP {status_code}")


class ProviderStreamError(LitestarMCPError, ValueError):
    """Raised when a model provider stream is malformed, truncated, or incomplete."""

    finish_reason: "str | None"
    """Optional terminal finish or stop reason reported before the stream failed."""

    def __init__(self, message: "str", *, finish_reason: "str | None" = None) -> "None":
        """Initialize the error with a message and optional terminal finish reason."""
        self.finish_reason = finish_reason
        super().__init__(message)


class ProviderUsage(msgspec.Struct, frozen=True, gc=False, kw_only=True):
    """Normalized token accounting extracted from a completed provider stream."""

    input_tokens: "int"
    """Total input token count reported for the model step."""
    output_tokens: "int"
    """Visible output token count excluding reasoning tokens where separated."""
    thought_tokens: "int | None" = None
    """Optional reasoning token count reported for the model step."""
    cached_input_tokens: "int | None" = None
    """Optional cached input token count reported for the model step."""
    cache_write_input_tokens: "int | None" = None
    """Optional cache-creation input token count reported for the model step."""


class ProviderToolCall(msgspec.Struct, frozen=True, kw_only=True):
    """Completed, validated tool invocation emitted at the end of a provider stream."""

    call_id: "str"
    """Unique correlation identifier for the tool invocation."""
    name: "str"
    """Name of the tool requested by the model."""
    arguments: "dict[str, Any]"
    """Decoded JSON object arguments for the tool invocation."""


class ProviderStreamSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Terminal accounting, replay state, and tool calls for one provider stream."""

    finish_reason: "str | None" = None
    """Provider finish or stop reason."""
    response_model: "str | None" = None
    """Resolved model identifier echoed by the provider."""
    usage: "ProviderUsage | None" = None
    """Token accounting when reported by the provider."""
    cost_usd: "float | None" = None
    """Optional request cost in USD."""
    complete: "bool" = False
    """Whether the stream reached a valid terminal completion state."""
    tool_calls: "tuple[ProviderToolCall, ...]" = ()
    """Completed tool calls validated for release after stream completion."""
    replay: "dict[str, Any] | None" = None
    """Opaque JSON-serializable wire state to replay on subsequent turns."""


class DialectState(Protocol):
    """Incremental wire-protocol parser implemented by each model provider dialect."""

    reads_error_body: "bool"
    """Whether non-2xx responses should read a bounded error body for status remapping."""

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        """Consume one framed event, appending live deltas to ``out``.

        Returns:
            ``True`` when the dialect reached its terminal event and framing may stop.
        """
        ...

    def finish(self) -> "ProviderStreamSummary":
        """Finalize stream state and return the terminal summary."""
        ...

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        """Optionally remap a non-2xx HTTP status using provider headers or error body."""
        ...


class ProviderTransport:
    """Stream JSON model requests over ``httpx2.AsyncClient`` while preserving client ownership.

    Caller-supplied `httpx2.AsyncClient` instances are never closed by `aclose()`.
    Internally created clients disable HTTP redirect following to prevent leaking
    authentication headers across cross-origin redirects.
    """

    __slots__ = ("_client", "_max_frame_bytes", "_owns_client", "_timeout")

    def __init__(
        self,
        client: "httpx2.AsyncClient | None" = None,
        *,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
        timeout: "httpx2.Timeout | float | None" = None,
    ) -> "None":
        """Initialize the transport with an optional shared ``httpx2.AsyncClient``."""
        if isinstance(max_frame_bytes, bool) or max_frame_bytes < _MIN_FRAME_BYTES:
            msg = f"max_frame_bytes must be an integer of at least {_MIN_FRAME_BYTES}"
            raise ValueError(msg)
        self._client = client
        self._owns_client = client is None
        self._max_frame_bytes = max_frame_bytes
        self._timeout: httpx2.Timeout | float = (
            httpx2.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0) if timeout is None else timeout
        )

    async def stream_deltas(
        self,
        url: "str",
        *,
        headers: "Mapping[str, str]",
        payload: "Mapping[str, Any]",
        dialect: "ProviderDialect",
        state: "DialectState",
        incomplete_message: "str",
        replay_key: "str",
        model: "str",
        aws_sigv4: "SigV4Credentials | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """POST a JSON payload, decode streaming deltas via ``state``, and release terminal calls."""
        client = self._ensure_client()
        body = encode_json(payload)
        request_headers = self._prepare_headers(url, headers, body, dialect, aws_sigv4)

        async with client.stream(
            "POST",
            url,
            headers=request_headers,
            content=body,
            follow_redirects=False,
        ) as response:
            if response.status_code < _HTTP_OK_MIN or response.status_code >= _HTTP_OK_MAX:
                await self._raise_http_error(response, state)

            if dialect == "ollama_ndjson":
                async for delta in self._consume_ndjson(response, state):
                    yield delta
            elif dialect == "bedrock_eventstream":
                async for delta in self._consume_eventstream(response, state):
                    yield delta
            else:
                async for delta in self._consume_sse(response, state):
                    yield delta

        summary = state.finish()
        replay = (
            ProviderReplay(provider_key=replay_key, model=model, state=summary.replay)
            if summary.replay is not None
            else None
        )
        yield _usage_delta(summary, replay)
        if not summary.complete:
            raise _incomplete_stream_error(incomplete_message, summary.finish_reason)
        for call in summary.tool_calls:
            yield ModelDelta(
                event_type="tool_call",
                call_id=call.call_id,
                tool_name=call.name,
                arguments=call.arguments,
            )

    async def post_json(
        self,
        url: "str",
        *,
        headers: "Mapping[str, str]",
        payload: "Mapping[str, Any]",
        error_message: "str" = "Model provider returned invalid JSON",
    ) -> "dict[str, Any]":
        """POST a JSON payload over ``httpx2.AsyncClient`` and decode a JSON object response."""
        client = self._ensure_client()
        response = await client.post(
            url,
            headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
            content=encode_json(payload),
            follow_redirects=False,
        )
        if response.status_code < _HTTP_OK_MIN or response.status_code >= _HTTP_OK_MAX:
            raise ProviderHTTPError(response.status_code, retry_after=_parse_retry_after(response.headers))
        return decode_json_object(response.content, error_message)

    async def get_json(
        self,
        url: "str",
        *,
        headers: "Mapping[str, str]",
        error_message: "str" = "Model provider returned invalid JSON",
    ) -> "dict[str, Any]":
        """GET a JSON endpoint over ``httpx2.AsyncClient`` and decode a JSON object response."""
        client = self._ensure_client()
        response = await client.get(
            url,
            headers={"Accept": "application/json", **headers},
            follow_redirects=False,
        )
        if response.status_code < _HTTP_OK_MIN or response.status_code >= _HTTP_OK_MAX:
            raise ProviderHTTPError(response.status_code, retry_after=_parse_retry_after(response.headers))
        return decode_json_object(response.content, error_message)

    async def aclose(self) -> "None":
        """Close an internally created ``httpx2.AsyncClient``."""
        if self._client is not None and self._owns_client:
            client, self._client = self._client, None
            await client.aclose()

    def _ensure_client(self) -> "httpx2.AsyncClient":
        if self._client is None:
            self._client = httpx2.AsyncClient(follow_redirects=False, timeout=self._timeout)
        return self._client

    @staticmethod
    def _prepare_headers(
        url: "str",
        headers: "Mapping[str, str]",
        body: "bytes",
        dialect: "ProviderDialect",
        aws_sigv4: "SigV4Credentials | None",
    ) -> "dict[str, str]":
        content_type = "application/json"
        if aws_sigv4 is not None:
            signed = sign_sigv4_headers(aws_sigv4, "POST", url, body, content_type)
            signed_lower = {key.lower() for key in signed}
            merged = {**signed, **{key: value for key, value in headers.items() if key.lower() not in signed_lower}}
            if "accept" not in {key.lower() for key in merged}:
                merged["accept"] = "application/vnd.amazon.eventstream"
            return merged
        accept = (
            "application/vnd.amazon.eventstream"
            if dialect == "bedrock_eventstream"
            else ("application/x-ndjson" if dialect == "ollama_ndjson" else "text/event-stream")
        )
        return {"Content-Type": content_type, "Accept": accept, **headers}

    async def _raise_http_error(self, response: "httpx2.Response", state: "DialectState") -> "None":
        status = response.status_code
        retry_after = _parse_retry_after(response.headers)
        error_body = b""
        if state.reads_error_body:
            collected = bytearray()
            async for chunk in response.aiter_bytes():
                remaining = self._max_frame_bytes - len(collected)
                if remaining <= 0:
                    break
                collected.extend(chunk[:remaining])
            error_body = bytes(collected)
        mapped = state.map_error_status(status, response.headers, error_body)
        resolved_status = mapped if mapped is not None else status
        if resolved_status == _HTTP_OVERLOADED and retry_after is not None:
            msg = f"Model provider returned HTTP {resolved_status} (retry after {retry_after:g}s)"
            raise ProviderHTTPError(resolved_status, msg, retry_after=retry_after)
        raise ProviderHTTPError(resolved_status, retry_after=retry_after)

    async def _consume_sse(
        self,
        response: "httpx2.Response",
        state: "DialectState",
    ) -> "AsyncIterator[ModelDelta]":
        event_source = httpx2.EventSource(response, max_event_size=self._max_frame_bytes)
        out: list[ModelDelta] = []
        try:
            async for sse in event_source:
                if not sse.data:
                    continue
                event_name = sse.event or None
                terminal = state.on_event(event_name, sse.data.encode("utf-8"), out)
                if out:
                    for delta in out:
                        yield delta
                    out.clear()
                if terminal:
                    return
        except httpx2.SSEError as exc:
            msg = "Model provider SSE stream framing is invalid or exceeds the size limit"
            raise ProviderStreamError(msg) from exc

    async def _consume_ndjson(
        self,
        response: "httpx2.Response",
        state: "DialectState",
    ) -> "AsyncIterator[ModelDelta]":
        buffer = bytearray()
        out: list[ModelDelta] = []
        max_bytes = self._max_frame_bytes
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            start = 0
            while True:
                newline = chunk.find(b"\n", start)
                if newline == -1:
                    tail = chunk[start:]
                    if len(buffer) + len(tail) > max_bytes:
                        msg = "Model provider stream line exceeds the size limit"
                        raise ProviderStreamError(msg)
                    buffer.extend(tail)
                    break
                segment = chunk[start:newline]
                if len(buffer) + len(segment) > max_bytes:
                    msg = "Model provider stream line exceeds the size limit"
                    raise ProviderStreamError(msg)
                if buffer:
                    buffer.extend(segment)
                    line = bytes(buffer).rstrip(b"\r")
                    buffer.clear()
                else:
                    line = segment.rstrip(b"\r")
                start = newline + 1
                if not line:
                    continue
                terminal = state.on_event(None, line, out)
                if out:
                    for delta in out:
                        yield delta
                    out.clear()
                if terminal:
                    return
        if buffer:
            line = bytes(buffer).rstrip(b"\r")
            if line:
                state.on_event(None, line, out)
                for delta in out:
                    yield delta
                out.clear()

    async def _consume_eventstream(
        self,
        response: "httpx2.Response",
        state: "DialectState",
    ) -> "AsyncIterator[ModelDelta]":
        decoder = EventStreamDecoder(self._max_frame_bytes)
        out: list[ModelDelta] = []
        try:
            async for chunk in response.aiter_bytes():
                for message in decoder.feed(chunk):
                    if message.message_type == "exception":
                        event_name: str | None = f":exception:{message.exception_type}"
                    elif message.message_type == "error":
                        msg = "Bedrock returned a stream error"
                        raise ProviderStreamError(msg)
                    else:
                        event_name = message.event_type or None
                    terminal = state.on_event(event_name, message.payload, out)
                    if out:
                        for delta in out:
                            yield delta
                        out.clear()
                    if terminal:
                        return
            decoder.finish()
        except EventStreamFrameError as exc:
            msg = "Model provider stream framing is invalid"
            raise ProviderStreamError(msg) from exc


def decode_json_object(data: "str | bytes", error_message: "str") -> "dict[str, Any]":
    """Decode ``data`` as a JSON object, raising ``ProviderStreamError(error_message)`` on failure."""
    try:
        parsed = decode_json(data)
    except (SerializationException, msgspec.DecodeError, ValueError, TypeError) as exc:
        raise ProviderStreamError(error_message) from exc
    if not isinstance(parsed, dict):
        raise ProviderStreamError(error_message)
    return parsed


def non_negative_int(value: "Any") -> "int | None":
    """Return ``value`` if it is a non-bool non-negative ``int``, otherwise ``None``."""
    if type(value) is int and value >= 0:
        return value
    return None


def validate_service_tier(
    tier: "ServiceTier | None",
    supported: "Collection[str]",
    provider: "str",
) -> "str | None":
    """Validate an optional service tier against a provider's supported tier set."""
    if tier is None:
        return None
    if not isinstance(tier, str) or tier not in supported:
        supported_list = ", ".join(sorted(supported))
        msg = f"{provider} does not support service_tier {tier!r}; supported tiers: {supported_list}"
        raise ValueError(msg)
    return tier


def normalize_output_schema(schema: "type[Any] | Mapping[str, Any]") -> "tuple[str, dict[str, Any]]":
    """Normalize a JSON Schema mapping or Python type into ``(name, unwrapped_schema)``."""
    if isinstance(schema, Mapping):
        resolved = unwrap_root_object_schema(dict(schema))
        if not resolved:
            msg = "Response schema mapping must not be empty"
            raise ValueError(msg)
        return _normalize_schema_name(resolved.get("title")), resolved

    built = type_to_output_schema(schema)
    if built is None:
        msg = f"Response schema type {schema!r} must resolve to a JSON Schema object"
        raise ValueError(msg)
    raw_name = built.get("title") or getattr(schema, "__name__", None)
    return _normalize_schema_name(raw_name), built


def _normalize_schema_name(raw_name: "Any") -> "str":
    if not isinstance(raw_name, str) or not raw_name.strip():
        return "output"
    cleaned = _SCHEMA_NAME_RE.sub("_", raw_name.strip()).strip("-")
    return cleaned or "output"


def _parse_retry_after(headers: "httpx2.Headers") -> "float | None":
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0.0 else None


def collect_system_text(message: "AgentMessage") -> "str":
    """Join non-empty text parts from a system message with blank lines."""
    text_parts = [part.text for part in message.iter_parts() if part.type == "text" and part.text]
    return "\n\n".join(text_parts)


def _usage_delta(summary: "ProviderStreamSummary", replay: "ProviderReplay | None") -> "ModelDelta":
    usage = summary.usage
    return ModelDelta(
        event_type="usage",
        prompt_tokens=usage.input_tokens if usage is not None else None,
        completion_tokens=usage.output_tokens if usage is not None else None,
        thought_tokens=usage.thought_tokens if usage is not None else None,
        cached_input_tokens=usage.cached_input_tokens if usage is not None else None,
        cache_write_input_tokens=usage.cache_write_input_tokens if usage is not None else None,
        response_model=summary.response_model,
        finish_reason=summary.finish_reason,
        cost_usd=summary.cost_usd,
        provider_replay=replay,
    )


def _incomplete_stream_error(message: "str", finish_reason: "str | None") -> "ProviderStreamError":
    if finish_reason:
        detail = f"{message} (finish_reason={finish_reason})"
        return ProviderStreamError(detail, finish_reason=finish_reason)
    return ProviderStreamError(message)

"""Anthropic Messages streaming adapter with signed assistant content replay."""

import os
import secrets
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from typing_extensions import Required

from litestar_mcp.agent.models import ModelDelta
from litestar_mcp.agent.providers._history import WireHistoryMemo
from litestar_mcp.agent.providers._http import (
    DEFAULT_MAX_FRAME_BYTES,
    ProviderHTTPError,
    ProviderStreamError,
    ProviderStreamSummary,
    ProviderToolCall,
    ProviderTransport,
    ProviderUsage,
    decode_json_object,
    non_negative_int,
)
from litestar_mcp.core.serialization import to_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.spec import AgentMessage
    from litestar_mcp.core.tools import Tool, ToolResult

__all__ = ("AnthropicOutputConfig", "AnthropicProvider", "AnthropicThinking")

_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
_STREAM_ERROR = "Anthropic returned a stream error"
_VALID_BLOCK_TYPES: "frozenset[str]" = frozenset({"text", "thinking", "redacted_thinking", "tool_use"})
_COMPLETE_STOP_REASONS: "frozenset[str]" = frozenset({"end_turn", "stop_sequence", "tool_use"})
_ERROR_STATUS_MAP: "dict[str, int]" = {
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


class AnthropicThinking(TypedDict, total=False):
    """Thinking configuration accepted by the selected Claude model."""

    type: Required[Literal["adaptive", "enabled", "disabled"]]
    """Control whether and how the model reasons before responding."""
    budget_tokens: int
    """Token budget for explicit thinking mode."""
    display: Literal["summarized", "omitted"]
    """Display mode for any reasoning summary returned by the API."""


class _OutputFormat(TypedDict):
    type: Literal["json_schema"]
    schema: dict[str, Any]


class AnthropicOutputConfig(TypedDict, total=False):
    """Provider-specific effort and structured JSON output options."""

    effort: Literal["low", "medium", "high", "xhigh", "max"]
    """Reasoning effort supported by the selected model."""
    format: _OutputFormat
    """JSON Schema definition for structured output."""


class AnthropicProvider:
    """Stream the Anthropic Messages API and retain signed content blocks for replay."""

    provider_name = "anthropic"

    def __init__(
        self,
        model: "str",
        *,
        api_key: "str | None" = None,
        max_tokens: "int" = 4096,
        anthropic_version: "str" = "2023-06-01",
        base_url: "str" = _ANTHROPIC_BASE_URL,
        thinking: "AnthropicThinking | None" = None,
        output_config: "AnthropicOutputConfig | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the Anthropic Messages streaming adapter."""
        if isinstance(max_tokens, bool) or max_tokens <= 0:
            msg = "Anthropic max_tokens must be positive"
            raise ValueError(msg)
        self.model = model
        resolved_base = base_url.rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else (os.getenv("ANTHROPIC_API_KEY") if resolved_base == _ANTHROPIC_BASE_URL else None)
        )
        self.max_tokens = max_tokens
        self.anthropic_version = anthropic_version
        self.thinking: dict[str, Any] | None = dict(thinking) if thinking is not None else None
        self.output_config: dict[str, Any] | None = dict(output_config) if output_config is not None else None
        self.url = f"{resolved_base}/messages"
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"{self.provider_name}:{self.url}:{scope}"
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
        self._client_supplies_auth = client is not None
        self._history_memo = WireHistoryMemo()

    async def __aenter__(self) -> "Self":
        """Enter the asynchronous context manager."""
        return self

    async def __aexit__(self, *args: "object") -> "None":
        """Close the internally owned HTTP client on context exit."""
        await self.aclose()

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
    ) -> "AsyncIterator[ModelDelta]":
        """Stream one Anthropic Messages request and release tool calls after ``message_stop``."""
        if not self.api_key and not self._client_supplies_auth:
            msg = "Anthropic requires an API key"
            raise ValueError(msg)
        system = [message.content for message in messages if message.role == "system" and message.content]
        if system_instruction:
            system.insert(0, system_instruction)
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self._history(messages),
            "stream": True,
        }
        if system:
            payload["system"] = "\n\n".join(system)
        if self.thinking is not None:
            payload["thinking"] = self.thinking
        if self.output_config is not None:
            payload["output_config"] = self.output_config
        if tools:
            payload["tools"] = [
                {"name": tool.name, "description": tool.description, "input_schema": tool.input_schema}
                for tool in tools
            ]

        headers = {"anthropic-version": self.anthropic_version}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        state = _AnthropicDialectState()
        async for delta in self._transport.stream_deltas(
            self.url,
            headers=headers,
            payload=payload,
            dialect="anthropic",
            state=state,
            incomplete_message="Anthropic did not complete successfully",
            replay_key=self.replay_key,
            model=self.model,
        ):
            yield delta

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    def _history(self, messages: "Sequence[AgentMessage]") -> "list[dict[str, Any]]":
        history: list[dict[str, Any]] = []
        fragment, variant, build = self._history_memo.fragment, self.model, self._content_blocks
        for message in messages:
            if message.role == "system":
                continue
            role, content = fragment(message, variant, build)
            if not content:
                continue
            if history and history[-1]["role"] == role:
                history[-1]["content"].extend(content)
            else:
                history.append({"role": role, "content": list(content)})
        return history

    def _content_blocks(self, message: "AgentMessage") -> "tuple[str, list[dict[str, Any]]]":
        role = message.role
        if role == "tool":
            return "user", [self._tool_output(result) for result in message.tool_results]
        replay = message.provider_replay
        if (
            role == "assistant"
            and replay is not None
            and replay.provider_key == self.replay_key
            and replay.model == self.model
        ):
            raw_content = replay.state.get("content")
            if isinstance(raw_content, list):
                return role, raw_content
        content: list[dict[str, Any]] = [{"type": "text", "text": message.content}] if message.content else []
        content.extend(
            {"type": "tool_use", "id": call.call_id, "name": call.name, "input": call.arguments}
            for call in message.tool_calls
        )
        return role, content

    @staticmethod
    def _tool_output(result: "ToolResult") -> "dict[str, Any]":
        if not result.call_id:
            msg = "Anthropic tool output requires a call ID"
            raise ValueError(msg)
        if result.is_error:
            return {
                "type": "tool_result",
                "tool_use_id": result.call_id,
                "content": result.error or "Tool failed",
                "is_error": True,
            }
        return {
            "type": "tool_result",
            "tool_use_id": result.call_id,
            "content": to_json(result.content),
        }


class _AnthropicBlock:
    """Mutable accumulator for one streamed Anthropic content block."""

    __slots__ = ("arguments", "fields", "signature", "text", "thinking")

    def __init__(self, fields: "dict[str, Any]") -> "None":
        self.fields = fields
        self.text: list[str] | None = None
        self.thinking: list[str] | None = None
        self.signature: list[str] | None = None
        self.arguments: list[str] = []

    @property
    def kind(self) -> "str | None":
        value = self.fields.get("type")
        return value if isinstance(value, str) else None

    def append_field(self, field_name: "str", value: "str") -> "None":
        buf = getattr(self, field_name)
        if buf is None:
            initial = self.fields.get(field_name)
            buf = [initial] if isinstance(initial, str) and initial else []
            setattr(self, field_name, buf)
        buf.append(value)

    def close(self) -> "None":
        for field_name in ("text", "thinking", "signature"):
            buf = getattr(self, field_name)
            if buf is not None:
                self.fields[field_name] = "".join(buf)
                setattr(self, field_name, None)
        if self.arguments:
            raw = "".join(self.arguments)
            self.arguments.clear()
            if raw:
                self.fields["input"] = decode_json_object(
                    raw,
                    "Anthropic returned an invalid or incomplete tool call",
                )


class _AnthropicDialectState:
    """Incremental SSE parser for Anthropic Messages streams."""

    __slots__ = ("_blocks", "_model", "_open", "_stop_reason", "_stopped", "_usage", "reads_error_body")

    def __init__(self) -> "None":
        self.reads_error_body = False
        self._blocks: dict[int, _AnthropicBlock] = {}
        self._open: set[int] = set()
        self._usage: dict[str, Any] = {}
        self._model: str | None = None
        self._stop_reason: str | None = None
        self._stopped = False

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        parsed = decode_json_object(data, _STREAM_ERROR)
        raw_kind = parsed.get("type")
        kind = raw_kind if isinstance(raw_kind, str) else (event or "")

        if kind == "content_block_delta":
            self._on_block_delta(parsed, out)
        elif kind == "message_start":
            self._on_message_start(parsed, out)
        elif kind == "content_block_start":
            self._on_block_start(parsed, out)
        elif kind == "content_block_stop":
            index = _require_index(parsed.get("index"))
            if index not in self._open:
                msg = "Anthropic returned a stop for a closed or unknown block"
                raise ProviderStreamError(msg)
            self._open.remove(index)
            block = self._blocks.get(index)
            if block is not None:
                block.close()
        elif kind == "message_delta":
            delta = parsed.get("delta")
            if isinstance(delta, dict):
                reason = delta.get("stop_reason")
                if isinstance(reason, str) and reason:
                    self._stop_reason = reason
            usage = parsed.get("usage")
            if isinstance(usage, dict):
                self._usage.update((key, value) for key, value in usage.items() if value is not None)
        elif kind == "message_stop":
            self._stopped = True
            return True
        elif kind == "error":
            self._raise_stream_error(parsed.get("error"))
        return False

    def finish(self) -> "ProviderStreamSummary":
        if not self._stopped:
            msg = "Anthropic stream ended without message_stop"
            raise ProviderStreamError(msg)
        ordered = [self._blocks[key] for key in sorted(self._blocks)]
        tool_calls: list[ProviderToolCall] = []
        seen_ids: set[str] = set()
        for block in ordered:
            if block.kind != "tool_use":
                continue
            call_id = block.fields.get("id")
            name = block.fields.get("name")
            arguments = block.fields.get("input")
            if isinstance(call_id, str) and call_id and isinstance(name, str) and name and isinstance(arguments, dict):
                if call_id in seen_ids:
                    msg = "Anthropic returned duplicate tool call IDs"
                    raise ProviderStreamError(msg)
                seen_ids.add(call_id)
                tool_calls.append(ProviderToolCall(call_id=call_id, name=name, arguments=arguments))
            else:
                msg = "Anthropic returned an invalid or incomplete tool call"
                raise ProviderStreamError(msg)

        reason = self._stop_reason
        complete = not self._open and reason in _COMPLETE_STOP_REASONS and (not tool_calls) == (reason != "tool_use")
        replay = {"content": [block.fields for block in ordered]} if complete and ordered else None
        return ProviderStreamSummary(
            finish_reason=reason,
            response_model=self._model,
            usage=_extract_usage(self._usage),
            complete=complete,
            tool_calls=tuple(tool_calls) if complete else (),
            replay=replay,
        )

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        return None

    def _on_message_start(self, parsed: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        message = parsed.get("message")
        if not isinstance(message, dict):
            raise ProviderStreamError(_STREAM_ERROR)
        model = message.get("model")
        self._model = model if isinstance(model, str) else None
        usage = message.get("usage")
        if isinstance(usage, dict):
            self._usage.update((key, value) for key, value in usage.items() if value is not None)
        content = message.get("content")
        if isinstance(content, list):
            for index, raw_block in enumerate(content):
                if not isinstance(raw_block, dict):
                    continue
                if raw_block.get("type") == "text":
                    text = raw_block.get("text")
                    if isinstance(text, str) and text:
                        out.append(ModelDelta(event_type="delta", text=text))
                self._blocks[index] = _AnthropicBlock(dict(raw_block))

    def _on_block_start(self, parsed: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        index = _require_index(parsed.get("index"))
        raw_block = parsed.get("content_block")
        fields = dict(raw_block) if isinstance(raw_block, dict) else {}
        kind = fields.get("type")
        if index in self._blocks or not isinstance(kind, str) or kind not in _VALID_BLOCK_TYPES:
            msg = "Anthropic returned an invalid or unsupported content block"
            raise ProviderStreamError(msg)
        if kind == "text":
            text = fields.get("text")
            if isinstance(text, str) and text:
                out.append(ModelDelta(event_type="delta", text=text))
        self._blocks[index] = _AnthropicBlock(fields)
        self._open.add(index)

    @staticmethod
    def _require_str_delta(
        block: "_AnthropicBlock", delta: "dict[str, Any]", expected_kind: "str", field: "str", label: "str"
    ) -> "str":
        if block.kind != expected_kind:
            msg = f"Anthropic returned {label} for a non-{expected_kind} block"
            raise ProviderStreamError(msg)
        value = delta.get(field)
        if not isinstance(value, str):
            raise ProviderStreamError(_STREAM_ERROR)
        return value

    def _on_block_delta(self, parsed: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        index = _require_index(parsed.get("index"))
        if index not in self._open:
            msg = "Anthropic returned a delta for a closed or unknown block"
            raise ProviderStreamError(msg)
        delta = parsed.get("delta")
        block = self._blocks.get(index)
        if not isinstance(delta, dict) or block is None:
            raise ProviderStreamError(_STREAM_ERROR)
        delta_kind = delta.get("type")
        if delta_kind == "input_json_delta":
            if block.kind != "tool_use":
                msg = "Anthropic returned arguments for a non-tool block"
                raise ProviderStreamError(msg)
            partial = delta.get("partial_json")
            if not isinstance(partial, str):
                raise ProviderStreamError(_STREAM_ERROR)
            block.arguments.append(partial)
        elif delta_kind == "text_delta":
            value = self._require_str_delta(block, delta, "text", "text", "text")
            block.append_field("text", value)
            if value:
                out.append(ModelDelta(event_type="delta", text=value))
        elif delta_kind == "thinking_delta":
            value = self._require_str_delta(block, delta, "thinking", "thinking", "thinking")
            block.append_field("thinking", value)
            if value:
                out.append(ModelDelta(event_type="thought", text=value, thought=value))
        elif delta_kind == "signature_delta":
            value = self._require_str_delta(block, delta, "thinking", "signature", "a signature")
            block.append_field("signature", value)

    @staticmethod
    def _raise_stream_error(error: "Any") -> "None":
        if isinstance(error, dict):
            error_type = error.get("type")
            if isinstance(error_type, str) and (status := _ERROR_STATUS_MAP.get(error_type)) is not None:
                raise ProviderHTTPError(status)
        raise ProviderStreamError(_STREAM_ERROR)


def _require_index(value: "Any") -> "int":
    if type(value) is not int:
        raise ProviderStreamError(_STREAM_ERROR)
    return value


def _extract_usage(data: "dict[str, Any]") -> "ProviderUsage | None":
    input_tokens = non_negative_int(data.get("input_tokens"))
    output_tokens = non_negative_int(data.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    cached = non_negative_int(data.get("cache_read_input_tokens")) or 0
    created = non_negative_int(data.get("cache_creation_input_tokens"))
    return ProviderUsage(
        input_tokens=input_tokens + cached + (created or 0),
        output_tokens=output_tokens,
        cached_input_tokens=cached or None,
        cache_write_input_tokens=created,
    )

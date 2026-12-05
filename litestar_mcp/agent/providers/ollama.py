"""Streaming Ollama adapter using the native NDJSON chat API."""

import secrets
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from litestar_mcp.agent.models import ModelDelta
from litestar_mcp.agent.providers._history import WireHistoryMemo
from litestar_mcp.agent.providers._http import (
    DEFAULT_MAX_FRAME_BYTES,
    ProviderStreamError,
    ProviderStreamSummary,
    ProviderToolCall,
    ProviderTransport,
    ProviderUsage,
    decode_json_object,
    non_negative_int,
)
from litestar_mcp.agent.providers.chat import _scoped_replay, _tool_result_content, _tool_schema

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.spec import AgentMessage
    from litestar_mcp.core.tools import Tool

__all__ = ("OllamaProvider",)

_STREAM_ERROR = "Ollama returned a stream error"
_INVALID_CALL = "Ollama returned an invalid tool call"
_COMPLETE_DONE_REASONS: "frozenset[str]" = frozenset({"stop", "tool_calls"})


class OllamaProvider:
    """Stream a local or remote Ollama endpoint and replay native tool state."""

    provider_name = "ollama"
    operation = "chat"

    def __init__(
        self,
        model: "str",
        *,
        base_url: "str" = "http://localhost:11434",
        api_key: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        think: "bool | Literal['low', 'medium', 'high'] | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the Ollama native NDJSON streaming adapter."""
        self.model = model
        endpoint = base_url.rstrip("/")
        self.url = endpoint if endpoint.endswith("/api/chat") else f"{endpoint}/api/chat"
        self.api_key = api_key
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"ollama:chat:{self.url}:{scope}"
        self._think = think
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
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
        """Stream text and release completed tool calls after the native ``done`` frame."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._history(messages, system_instruction),
            "stream": True,
        }
        if self._think is not None:
            payload["think"] = self._think
        if tools:
            payload["tools"] = [_tool_schema(tool) for tool in tools]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        state = _OllamaDialectState()
        async for delta in self._transport.stream_deltas(
            self.url,
            headers=headers,
            payload=payload,
            dialect="ollama_ndjson",
            state=state,
            incomplete_message="Ollama did not complete successfully",
            replay_key=self.replay_key,
            model=self.model,
        ):
            yield delta

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    def _history(self, messages: "Sequence[AgentMessage]", system_instruction: "str | None") -> "list[dict[str, Any]]":
        history: list[dict[str, Any]] = []
        tool_names: dict[str, str] = {}
        model = self.model
        shared_variant: tuple[str, tuple[str, ...] | None] = (model, None)
        fragment = self._history_memo.fragment
        if system_instruction:
            history.append({"role": "system", "content": system_instruction})
        for message in messages:
            if message.role == "tool":
                resolved_names = self._resolve_tool_names(message, tool_names)
                history.extend(
                    fragment(
                        message,
                        (model, resolved_names),
                        partial(self._wire_messages, tool_names=resolved_names),
                    )
                )
                continue
            if message.role == "assistant":
                tool_names.update((call.call_id, call.name) for call in message.tool_calls)
            history.extend(fragment(message, shared_variant, self._wire_messages))
        return history

    @staticmethod
    def _resolve_tool_names(message: "AgentMessage", seen_names: "dict[str, str]") -> "tuple[str, ...]":
        resolved: list[str] = []
        for result in message.tool_results:
            name = result.name or seen_names.get(result.call_id, "")
            if not name:
                msg = "Ollama tool result requires a tool name"
                raise ValueError(msg)
            resolved.append(name)
        return tuple(resolved)

    def _wire_messages(
        self,
        message: "AgentMessage",
        tool_names: "tuple[str, ...] | None" = None,
    ) -> "list[dict[str, Any]]":
        if message.role == "tool":
            names = tool_names or ()
            return [
                {
                    "role": "tool",
                    "tool_name": name,
                    "content": _tool_result_content(result),
                }
                for result, name in zip(message.tool_results, names, strict=True)
            ]
        wire: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.role == "assistant":
            replay = _scoped_replay(message, self.replay_key, self.model)
            if isinstance(replay.get("thinking"), str):
                wire["thinking"] = replay["thinking"]
            if isinstance(replay.get("tool_calls"), list):
                wire["tool_calls"] = replay["tool_calls"]
            elif message.tool_calls:
                wire["tool_calls"] = [
                    {"function": {"name": call.name, "arguments": call.arguments}} for call in message.tool_calls
                ]
        return [wire]


class _OllamaDialectState:
    """Incremental NDJSON parser for Ollama ``/api/chat`` streams."""

    __slots__ = (
        "_done",
        "_done_reason",
        "_done_reason_valid",
        "_native_calls",
        "_response_model",
        "_thinking",
        "_usage",
        "reads_error_body",
    )

    def __init__(self) -> "None":
        self.reads_error_body = False
        self._thinking: list[str] = []
        self._native_calls: list[Any] = []
        self._response_model: str | None = None
        self._done = False
        self._done_reason: str | None = None
        self._done_reason_valid = True
        self._usage: ProviderUsage | None = None

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        frame = decode_json_object(data, _STREAM_ERROR)
        if frame.get("error"):
            raise ProviderStreamError(_STREAM_ERROR)

        model = frame.get("model")
        if isinstance(model, str) and model:
            self._response_model = model

        message = frame.get("message")
        if isinstance(message, dict):
            thinking = message.get("thinking")
            if isinstance(thinking, str):
                self._thinking.append(thinking)
            raw_calls = message.get("tool_calls")
            if raw_calls is not None:
                if not isinstance(raw_calls, list):
                    raise ProviderStreamError(_INVALID_CALL)
                self._native_calls.extend(raw_calls)
            text = message.get("content")
            if isinstance(text, str) and text:
                out.append(ModelDelta(event_type="delta", text=text))

        if frame.get("done") is not True:
            return False

        self._done = True
        raw_reason = frame.get("done_reason")
        if raw_reason is None:
            self._done_reason = None
            self._done_reason_valid = True
        elif isinstance(raw_reason, str):
            self._done_reason = raw_reason
            self._done_reason_valid = raw_reason in _COMPLETE_DONE_REASONS
        else:
            self._done_reason = None
            self._done_reason_valid = False

        input_tokens = non_negative_int(frame.get("prompt_eval_count"))
        output_tokens = non_negative_int(frame.get("eval_count"))
        if input_tokens is not None and output_tokens is not None:
            raw_cached = non_negative_int(frame.get("prompt_eval_cached_count")) or 0
            cached = raw_cached if raw_cached <= input_tokens else 0
            self._usage = ProviderUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached or None,
            )
        return True

    def finish(self) -> "ProviderStreamSummary":
        if not self._done:
            msg = "Ollama stream ended without a done frame"
            raise ProviderStreamError(msg)
        complete = self._done_reason_valid
        tool_calls: list[ProviderToolCall] = []
        if complete:
            seen: set[str] = set()
            for raw_call in self._native_calls:
                call = _build_call(raw_call)
                if call.call_id in seen:
                    msg = "Ollama returned duplicate tool call IDs"
                    raise ProviderStreamError(msg)
                seen.add(call.call_id)
                tool_calls.append(call)

        replay: dict[str, Any] = {}
        if complete:
            thinking_text = "".join(self._thinking)
            if thinking_text:
                replay["thinking"] = thinking_text
            if self._native_calls:
                replay["tool_calls"] = self._native_calls

        return ProviderStreamSummary(
            finish_reason=self._done_reason,
            response_model=self._response_model,
            usage=self._usage,
            complete=complete,
            tool_calls=tuple(tool_calls),
            replay=replay or None,
        )

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        return None


def _build_call(raw: "Any") -> "ProviderToolCall":
    if not isinstance(raw, dict):
        raise ProviderStreamError(_INVALID_CALL)
    fn = raw.get("function")
    if fn is not None and not isinstance(fn, dict):
        raise ProviderStreamError(_INVALID_CALL)
    fn_dict = fn or {}
    name = fn_dict.get("name")
    arguments = fn_dict.get("arguments")
    if not isinstance(name, str) or not name or not isinstance(arguments, dict):
        raise ProviderStreamError(_INVALID_CALL)
    raw_id = raw.get("id")
    if not raw_id:
        call_id = f"ollama-{secrets.token_hex(8)}"
    elif isinstance(raw_id, str):
        call_id = raw_id
    else:
        raise ProviderStreamError(_INVALID_CALL)
    return ProviderToolCall(call_id=call_id, name=name, arguments=arguments)

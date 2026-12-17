"""Streaming Chat Completions adapters for OpenRouter and OpenAI-compatible APIs."""

import math
import os
import secrets
from copy import deepcopy
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

import msgspec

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
from litestar_mcp.core.serialization import encode_json, to_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.spec import AgentMessage
    from litestar_mcp.core.tools import Tool, ToolResult

__all__ = ("ChatProfile", "OpenAICompatibleProvider", "OpenRouterProvider")

ChatProfile = Literal["openai", "groq", "deepseek", "mistral", "xai", "vllm", "openrouter"]

_STREAM_ERROR = "Chat Completions returned a stream error"
_MISTRAL_CALL_ID_LEN = 9
_REQUEST_FIELDS: "frozenset[str]" = frozenset(
    {"model", "messages", "stream", "n", "tools", "functions", "function_call", "provider"}
)
_OPENROUTER_ROUTING_FIELDS: "tuple[str, ...]" = (
    "models",
    "plugins",
    "preset",
    "provider",
    "route",
    "service_tier",
    "session_id",
)


class _Profile(msgspec.Struct, frozen=True, gc=False):
    base_url: "str"
    key_env: "str"
    include_usage: "bool" = False
    reasoning_field: "str | None" = None
    default_model: "str | None" = None


_PROFILES: "dict[ChatProfile, _Profile]" = {
    "openai": _Profile("https://api.openai.com/v1", "OPENAI_API_KEY", True, default_model="gpt-6.2-sol"),
    "groq": _Profile("https://api.groq.com/openai/v1", "GROQ_API_KEY", default_model="openai/gpt-oss-120b"),
    "deepseek": _Profile(
        "https://api.deepseek.com",
        "DEEPSEEK_API_KEY",
        True,
        "reasoning_content",
        default_model="deepseek-flash",
    ),
    "mistral": _Profile("https://api.mistral.ai/v1", "MISTRAL_API_KEY", default_model="mistral-large-latest"),
    "xai": _Profile("https://api.x.ai/v1", "XAI_API_KEY", default_model="grok-4.7"),
    "vllm": _Profile("http://localhost:8000/v1", "VLLM_API_KEY", True),
    "openrouter": _Profile(
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        False,
        "reasoning",
        default_model="google/gemini-4-hydrogen",
    ),
}


class OpenAICompatibleProvider:
    """Stream one Chat Completions endpoint with profile-aware wire formatting and replay."""

    operation = "chat"

    def __init__(
        self,
        model: "str | None" = None,
        *,
        profile: "ChatProfile" = "openai",
        base_url: "str | None" = None,
        api_key: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        request_options: "Mapping[str, Any] | None" = None,
        provider_policy: "Mapping[str, Any] | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the Chat Completions adapter for the selected provider profile."""
        if profile not in _PROFILES:
            msg = "Unknown Chat Completions provider profile"
            raise ValueError(msg)
        config = _PROFILES[profile]
        resolved_model = model if model is not None else config.default_model
        if resolved_model is None:
            msg = f"Chat Completions profile {profile!r} requires an explicit model name"
            raise ValueError(msg)
        endpoint = (base_url or config.base_url).rstrip("/")
        self.model: str = resolved_model
        self.provider_name: str = profile
        self.url = endpoint if endpoint.endswith("/chat/completions") else f"{endpoint}/chat/completions"
        self.api_key = (
            api_key if api_key is not None else (os.getenv(config.key_env) if endpoint == config.base_url else None)
        )
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"{profile}:chat.completions:{self.url}:{scope}"
        self._profile = config
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
        self._history_memo = WireHistoryMemo()
        self._options = deepcopy(dict(request_options or {}))
        if _REQUEST_FIELDS.intersection(self._options):
            msg = "Chat Completions options cannot override runtime request fields"
            raise ValueError(msg)
        if config.include_usage:
            self._options.setdefault("stream_options", {"include_usage": True})
        if profile == "openrouter":
            self._options["provider"] = {
                "allow_fallbacks": False,
                "require_parameters": True,
                **deepcopy(dict(provider_policy or {})),
            }
            routing = {key: self._options[key] for key in _OPENROUTER_ROUTING_FIELDS if key in self._options}
            canonical = msgspec.to_builtins(routing, order="deterministic")
            self.replay_key += f":{sha256(encode_json(canonical)).hexdigest()}"
        elif provider_policy is not None:
            msg = "Provider routing policy is supported by OpenRouter"
            raise ValueError(msg)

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
        """Stream visible text output and release tool calls after complete accounting."""
        history = self._history(messages, system_instruction)
        payload: dict[str, Any] = {**self._options, "model": self.model, "messages": history, "stream": True}
        if tools:
            payload["tools"] = [_tool_schema(tool) for tool in tools]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        state = _OpenAIChatDialectState(self.provider_name)
        async for delta in self._transport.stream_deltas(
            self.url,
            headers=headers,
            payload=payload,
            dialect="openai_chat",
            state=state,
            incomplete_message="Chat Completions did not complete successfully",
            replay_key=self.replay_key,
            model=self.model,
        ):
            yield delta

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    def _history(self, messages: "Sequence[AgentMessage]", system_instruction: "str | None") -> "list[dict[str, Any]]":
        history: list[dict[str, Any]] = []
        mistral = self.provider_name == "mistral"
        aliases = self._mistral_call_aliases(messages) if mistral else {}
        model = self.model
        shared_variant: tuple[str, tuple[str, ...] | None] = (model, None)
        fragment = self._history_memo.fragment

        def build(message: "AgentMessage") -> "list[dict[str, Any]]":
            return self._wire_messages(message, aliases)

        if system_instruction:
            history.append({"role": "system", "content": system_instruction})
        for message in messages:
            variant = (model, _alias_key(message, aliases)) if mistral else shared_variant
            history.extend(fragment(message, variant, build))
        return history

    def _wire_messages(
        self,
        message: "AgentMessage",
        aliases: "Mapping[str, str]",
    ) -> "list[dict[str, Any]]":
        if message.role == "tool":
            return [
                {
                    "role": "tool",
                    "content": _tool_result_content(result),
                    "tool_call_id": aliases.get(result.call_id, result.call_id) if result.call_id else None,
                }
                for result in message.tool_results
            ]
        wire: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.role == "assistant":
            replay = _scoped_replay(message, self.replay_key, self.model)
            if isinstance(replay.get("tool_calls"), list):
                wire["tool_calls"] = replay["tool_calls"]
            elif message.tool_calls:
                wire["tool_calls"] = [
                    {
                        "id": aliases.get(call.call_id, call.call_id),
                        "type": "function",
                        "function": {"name": call.name, "arguments": to_json(call.arguments)},
                    }
                    for call in message.tool_calls
                ]
            if self.provider_name == "mistral" and isinstance(replay.get("content"), list):
                wire["content"] = replay["content"]
            if self.provider_name == "openrouter" and replay.get("reasoning_details"):
                wire["reasoning_details"] = replay["reasoning_details"]
            elif (field := self._profile.reasoning_field) is not None and isinstance(replay.get(field), str):
                wire[field] = replay[field]
        return [wire]

    def _mistral_call_aliases(self, messages: "Sequence[AgentMessage]") -> "dict[str, str]":
        ids = dict.fromkeys(
            call.call_id
            for message in messages
            if message.role == "assistant"
            for call in message.tool_calls
            if call.call_id
        )
        reserved = {
            call_id
            for call_id in ids
            if len(call_id) == _MISTRAL_CALL_ID_LEN and call_id.isascii() and call_id.isalnum()
        }
        for message in messages:
            replay = _scoped_replay(message, self.replay_key, self.model)
            native_calls = replay.get("tool_calls")
            if message.role == "assistant" and isinstance(native_calls, list):
                reserved.update(
                    call["id"] for call in native_calls if isinstance(call, dict) and isinstance(call.get("id"), str)
                )

        used = set(reserved)
        aliases: dict[str, str] = {}
        for call_id in ids:
            if call_id in reserved:
                continue
            candidate = sha256(call_id.encode("utf-8")).hexdigest()[:_MISTRAL_CALL_ID_LEN]
            attempt = 0
            while candidate in used:
                attempt += 1
                candidate = sha256(f"{call_id}:{attempt}".encode()).hexdigest()[:_MISTRAL_CALL_ID_LEN]
            aliases[call_id] = candidate
            used.add(candidate)
        return aliases


class OpenRouterProvider(OpenAICompatibleProvider):
    """Stream OpenRouter responses with explicit upstream routing options."""

    def __init__(
        self,
        model: "str" = "google/gemini-4-hydrogen",
        *,
        base_url: "str | None" = None,
        api_key: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        request_options: "Mapping[str, Any] | None" = None,
        provider_policy: "Mapping[str, Any] | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the OpenRouter Chat Completions streaming adapter."""
        super().__init__(
            model,
            profile="openrouter",
            base_url=base_url,
            api_key=api_key,
            client=client,
            request_options=request_options,
            provider_policy=provider_policy,
            replay_scope=replay_scope,
            max_frame_bytes=max_frame_bytes,
        )


class _CallAccumulator:
    """Accumulates streamed fragments for one indexed Chat Completions tool call."""

    __slots__ = ("fragments", "has_fragments", "id", "name", "native_arguments")

    def __init__(self) -> "None":
        self.id = ""
        self.name = ""
        self.fragments: list[str] = []
        self.has_fragments = False
        self.native_arguments: dict[str, Any] | None = None

    def append(self, item: "dict[str, Any]", *, native: "bool") -> "None":
        kind = item.get("type")
        if kind is not None and kind != "function":
            msg = "Chat Completions returned an unsupported tool call"
            raise ProviderStreamError(msg)
        raw_id = item.get("id")
        if raw_id:
            if not isinstance(raw_id, str) or (self.id and self.id != raw_id):
                msg = "Chat Completions returned an invalid tool call ID"
                raise ProviderStreamError(msg)
            self.id = raw_id
        raw_fn = item.get("function")
        if raw_fn is not None and raw_fn:
            if not isinstance(raw_fn, dict):
                msg = "Chat Completions returned invalid tool arguments"
                raise ProviderStreamError(msg)
            self._append_function(raw_fn, native=native)

    def complete(self) -> "tuple[ProviderToolCall, dict[str, Any]]":
        if not self.id or not self.name or (not self.has_fragments and self.native_arguments is None):
            msg = "Chat Completions returned an incomplete tool call"
            raise ProviderStreamError(msg)
        if self.native_arguments is not None:
            arguments = self.native_arguments
            wire_arguments: Any = self.native_arguments
        else:
            joined = "".join(self.fragments)
            arguments = decode_json_object(joined, "Chat Completions tool arguments must be a JSON object")
            wire_arguments = joined
        wire = {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": wire_arguments},
        }
        return ProviderToolCall(call_id=self.id, name=self.name, arguments=arguments), wire

    def _append_function(self, raw_fn: "dict[str, Any]", *, native: "bool") -> "None":
        raw_name = raw_fn.get("name")
        if raw_name:
            if not isinstance(raw_name, str) or (self.name and self.name != raw_name):
                msg = "Chat Completions returned an invalid tool name"
                raise ProviderStreamError(msg)
            self.name = raw_name
        raw_args = raw_fn.get("arguments")
        if raw_args is None:
            return
        if native and isinstance(raw_args, dict) and not self.has_fragments and self.native_arguments is None:
            self.native_arguments = raw_args
        elif isinstance(raw_args, str) and self.native_arguments is None:
            self.fragments.append(raw_args)
            self.has_fragments = True
        else:
            msg = "Chat Completions returned invalid tool arguments"
            raise ProviderStreamError(msg)


class _OpenAIChatDialectState:
    """Incremental SSE parser for OpenAI-compatible Chat Completions streams."""

    __slots__ = (
        "_accounting",
        "_calls",
        "_content_parts",
        "_done",
        "_finish_reason",
        "_mistral",
        "_mistral_text",
        "_mistral_text_seen",
        "_openrouter",
        "_reasoning",
        "_reasoning_details",
        "_reasoning_field",
        "_reasoning_seen",
        "_response_model",
        "_routed_provider",
        "reads_error_body",
    )

    def __init__(self, variant: "str | None") -> "None":
        self.reads_error_body = False
        self._reasoning_field: str | None = (
            "reasoning_content" if variant == "deepseek" else ("reasoning" if variant == "openrouter" else None)
        )
        self._openrouter = variant == "openrouter"
        self._mistral = variant == "mistral"
        self._calls: dict[int, _CallAccumulator] = {}
        self._reasoning_details: list[Any] = []
        self._reasoning: list[str] = []
        self._reasoning_seen = False
        self._content_parts: list[dict[str, Any]] = []
        self._mistral_text: list[str] = []
        self._mistral_text_seen = False
        self._accounting: dict[str, Any] = {}
        self._finish_reason: str | None = None
        self._response_model: str | None = None
        self._routed_provider: str | None = None
        self._done = False

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        if data == b"[DONE]" and event != "error":
            self._done = True
            return True
        if event == "error":
            raise ProviderStreamError(_STREAM_ERROR)
        frame = decode_json_object(data, _STREAM_ERROR)
        if frame.get("error"):
            raise ProviderStreamError(_STREAM_ERROR)
        self._consume_frame(frame, out)
        return False

    def finish(self) -> "ProviderStreamSummary":
        if not self._done or self._finish_reason is None:
            msg = "Chat Completions stream ended without a terminal event"
            raise ProviderStreamError(msg)
        finish = self._finish_reason
        has_calls = bool(self._calls)
        complete = (finish == "stop" and not has_calls) or (finish == "tool_calls" and has_calls)
        tool_calls: list[ProviderToolCall] = []
        wires: list[dict[str, Any]] = []
        if complete:
            seen: set[str] = set()
            for index in sorted(self._calls):
                call, wire = self._calls[index].complete()
                if call.call_id in seen:
                    msg = "Chat Completions returned duplicate tool call IDs"
                    raise ProviderStreamError(msg)
                seen.add(call.call_id)
                tool_calls.append(call)
                wires.append(wire)
        replay = self._build_replay(wires, complete=complete)
        return ProviderStreamSummary(
            finish_reason=finish,
            response_model=self._response_model,
            usage=self._extract_usage(),
            cost_usd=self._extract_cost() if self._openrouter else None,
            complete=complete,
            tool_calls=tuple(tool_calls),
            replay=replay,
        )

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        return None

    def _consume_frame(self, frame: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        model = frame.get("model")
        if isinstance(model, str) and model:
            self._response_model = model
        if self._openrouter and isinstance(frame.get("provider"), str):
            self._routed_provider = frame["provider"]
        self._merge_accounting(frame)

        choices = frame.get("choices")
        if not choices:
            return
        if not isinstance(choices, list):
            raise ProviderStreamError(_STREAM_ERROR)
        if len(choices) != 1 or not isinstance(choices[0], dict):
            msg = "Chat Completions returned multiple choices for one agent step"
            raise ProviderStreamError(msg)
        choice = choices[0]
        choice_index = choice.get("index")
        if choice_index is not None and (type(choice_index) is not int or choice_index != 0):
            msg = "Chat Completions returned multiple choices for one agent step"
            raise ProviderStreamError(msg)

        raw_delta = choice.get("delta")
        if raw_delta is None:
            delta: dict[str, Any] = {}
        elif isinstance(raw_delta, dict):
            delta = raw_delta
        else:
            raise ProviderStreamError(_STREAM_ERROR)

        self._update_finish_reason(choice.get("finish_reason"), delta)
        self._consume_tool_calls(delta.get("tool_calls"))
        self._consume_reasoning(delta)
        self._consume_content(delta.get("content"), delta.get("refusal"), out)

    def _merge_accounting(self, frame: "dict[str, Any]") -> "None":
        usage = frame.get("usage")
        if isinstance(usage, dict) and usage:
            self._accounting.update((key, value) for key, value in usage.items() if value is not None)
            return
        x_groq = frame.get("x_groq")
        if isinstance(x_groq, dict) and isinstance(x_groq.get("usage"), dict):
            self._accounting.update((key, value) for key, value in x_groq["usage"].items() if value is not None)

    def _update_finish_reason(self, finish: "Any", delta: "dict[str, Any]") -> "None":
        if self._finish_reason is not None:
            changed = finish is not None and finish != self._finish_reason
            has_output = any(key != "role" and bool(val) for key, val in delta.items())
            if changed or has_output:
                msg = "Chat Completions sent output after its finished choice"
                raise ProviderStreamError(msg)
        if finish is not None:
            if not isinstance(finish, str):
                msg = "Chat Completions returned an invalid finish reason"
                raise ProviderStreamError(msg)
            self._finish_reason = finish

    def _consume_tool_calls(self, raw_calls: "Any") -> "None":
        if not raw_calls:
            return
        if not isinstance(raw_calls, list):
            msg = "Chat Completions returned an unsupported tool call"
            raise ProviderStreamError(msg)
        for position, fragment in enumerate(raw_calls):
            if not isinstance(fragment, dict):
                msg = "Chat Completions returned an unsupported tool call"
                raise ProviderStreamError(msg)
            raw_index = fragment.get("index")
            index = position if raw_index is None and self._mistral else non_negative_int(raw_index)
            if index is None:
                msg = "Chat Completions returned a tool call without a valid index"
                raise ProviderStreamError(msg)
            acc = self._calls.get(index)
            if acc is None:
                acc = _CallAccumulator()
                self._calls[index] = acc
            acc.append(fragment, native=self._mistral)

    def _consume_reasoning(self, delta: "dict[str, Any]") -> "None":
        if self._reasoning_field is None:
            return
        reasoning = delta.get(self._reasoning_field)
        if self._openrouter:
            if not reasoning:
                reasoning = delta.get("reasoning_content")
            details = delta.get("reasoning_details")
            if isinstance(details, list):
                self._reasoning_details.extend(details)
        if isinstance(reasoning, str):
            self._reasoning.append(reasoning)
            self._reasoning_seen = True

    def _consume_content(self, content: "Any", refusal: "Any", out: "list[ModelDelta]") -> "None":
        if isinstance(content, str) and content:
            if self._mistral:
                self._mistral_text.append(content)
                self._mistral_text_seen = True
            out.append(ModelDelta(event_type="delta", text=content))
        elif isinstance(content, list):
            parts = [dict(part) for part in content if isinstance(part, dict)]
            for part in parts:
                part_type = part.get("type")
                if part_type == "text":
                    part_text = part.get("text")
                    if isinstance(part_text, str) and part_text:
                        out.append(ModelDelta(event_type="delta", text=part_text))
                elif part_type == "refusal":
                    part_refusal = part.get("refusal")
                    if isinstance(part_refusal, str) and part_refusal:
                        out.append(ModelDelta(event_type="delta", text=part_refusal))
            if self._mistral and parts:
                self._flush_mistral_text()
                for part in parts:
                    self._append_mistral_part(part)
        if isinstance(refusal, str) and refusal:
            out.append(ModelDelta(event_type="delta", text=refusal))

    def _flush_mistral_text(self) -> "None":
        if self._mistral_text_seen:
            self._content_parts.append({"type": "text", "text": "".join(self._mistral_text)})
            self._mistral_text.clear()
            self._mistral_text_seen = False

    def _append_mistral_part(self, part: "dict[str, Any]") -> "None":
        if (
            self._content_parts
            and part.get("type") == "thinking"
            and self._content_parts[-1].get("type") == "thinking"
            and self._content_parts[-1].get("closed") is False
        ):
            previous = self._content_parts[-1]
            existing = previous.get("thinking")
            merged: list[Any] = list(existing) if isinstance(existing, list) else []
            more = part.get("thinking")
            if isinstance(more, list):
                merged.extend(more)
            closed = part.pop("closed", True)
            previous.update(part)
            previous["thinking"] = merged
            previous["closed"] = closed
            return
        self._content_parts.append(part)

    def _build_replay(self, wires: "list[dict[str, Any]]", *, complete: "bool") -> "dict[str, Any] | None":
        replay: dict[str, Any] = {}
        if complete:
            if self._reasoning_details:
                replay["reasoning_details"] = self._reasoning_details
            elif self._reasoning_field is not None and self._reasoning_seen:
                replay[self._reasoning_field] = "".join(self._reasoning)
            if self._routed_provider is not None:
                replay["routed_provider"] = self._routed_provider
            if self._content_parts:
                self._flush_mistral_text()
                replay["content"] = self._content_parts
        if wires:
            replay["tool_calls"] = wires
        return replay or None

    def _extract_usage(self) -> "ProviderUsage | None":
        data = self._accounting
        input_tokens = non_negative_int(data.get("prompt_tokens"))
        completion = non_negative_int(data.get("completion_tokens"))
        if input_tokens is None or completion is None:
            return None
        comp_details = data.get("completion_tokens_details")
        prompt_details = data.get("prompt_tokens_details")
        raw_thoughts = (
            non_negative_int(comp_details.get("reasoning_tokens")) if isinstance(comp_details, dict) else None
        )
        thoughts = min(completion, raw_thoughts or 0)
        cached = non_negative_int(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else None
        if cached is None:
            cached = non_negative_int(data.get("prompt_cache_hit_tokens"))
        cache_write = (
            non_negative_int(prompt_details.get("cache_write_tokens")) if isinstance(prompt_details, dict) else None
        )
        return ProviderUsage(
            input_tokens=input_tokens,
            output_tokens=completion - thoughts,
            thought_tokens=thoughts or None,
            cached_input_tokens=cached or None,
            cache_write_input_tokens=cache_write,
        )

    def _extract_cost(self) -> "float | None":
        raw = self._accounting.get("cost")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw)
            if math.isfinite(value) and value >= 0.0:
                return value
        return None


def _tool_schema(tool: "Tool") -> "dict[str, Any]":
    return {
        "type": "function",
        "function": {"name": tool.name, "description": tool.description, "parameters": tool.input_schema},
    }


def _tool_result_content(result: "ToolResult") -> "str":
    if result.is_error:
        return to_json({"error": result.error})
    return result.content if isinstance(result.content, str) else to_json(result.content)


def _scoped_replay(message: "AgentMessage", replay_key: "str", model: "str") -> "Mapping[str, Any]":
    replay = message.provider_replay
    if replay is not None and replay.provider_key == replay_key and replay.model == model:
        return replay.state
    return {}


def _alias_key(message: "AgentMessage", aliases: "Mapping[str, str]") -> "tuple[str, ...]":
    if message.role == "assistant":
        return tuple(aliases.get(call.call_id, call.call_id) for call in message.tool_calls)
    if message.role == "tool":
        return tuple(aliases.get(res.call_id, res.call_id) for res in message.tool_results)
    return ()

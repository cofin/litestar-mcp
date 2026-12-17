"""OpenAI and Azure OpenAI adapters for streaming stateless Responses API calls."""

import base64
import os
import secrets
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from urllib.parse import urlsplit

from litestar_mcp.agent.models import ModelCapabilities, ModelDelta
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
    normalize_output_schema,
    validate_service_tier,
)
from litestar_mcp.core.serialization import to_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.models import GenerationOptions, ServiceTier
    from litestar_mcp.agent.spec import AgentMessage, ContentPart
    from litestar_mcp.core.tools import Tool

__all__ = ("AzureOpenAIProvider", "OpenAIProvider", "OpenAIReasoning")

_OPENAI_BASE_URL = "https://api.openai.com/v1"
_STREAM_ERROR = "Responses returned a stream error"
_HTTP_OVERLOADED = 529
_TERMINAL_EVENTS: "frozenset[str]" = frozenset({"response.completed", "response.failed", "response.incomplete"})
_AZURE_TRUSTED_SUFFIXES: "tuple[str, ...]" = (".openai.azure.com", ".services.ai.azure.com")
_SUPPORTED_SERVICE_TIERS: "tuple[str, ...]" = ("flex", "standard", "priority")
_SERVICE_TIER_MAP: "dict[str, str]" = {
    "flex": "flex",
    "standard": "default",
    "priority": "priority",
}
_ERROR_STATUS_MAP: "dict[str, int]" = {
    "overloaded": _HTTP_OVERLOADED,
    "overloaded_error": _HTTP_OVERLOADED,
    "server_overloaded": _HTTP_OVERLOADED,
    "rate_limit_exceeded": 429,
    "rate_limit_error": 429,
}


class OpenAIReasoning(TypedDict, total=False):
    """Responses reasoning settings supported by the selected model."""

    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    """Reasoning effort supported by the selected model."""
    summary: Literal["auto", "concise", "detailed"]
    """Level of detail for the reasoning summary."""


class OpenAIProvider:
    """Stream OpenAI Responses API calls and retain stateless replay items."""

    provider_name = "openai"
    supports_generation_options = True

    def __init__(
        self,
        model: "str" = "gpt-6.2-sol",
        *,
        api_key: "str | None" = None,
        base_url: "str" = _OPENAI_BASE_URL,
        reasoning: "OpenAIReasoning | None" = None,
        service_tier: "ServiceTier | None" = None,
        prompt_cache_key: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the OpenAI Responses streaming adapter."""
        validate_service_tier(service_tier, _SUPPORTED_SERVICE_TIERS, type(self).__name__)
        self.model = model
        resolved_base = base_url.rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else (os.getenv("OPENAI_API_KEY") if resolved_base == _OPENAI_BASE_URL else None)
        )
        self.reasoning: dict[str, Any] | None = dict(reasoning) if reasoning is not None else None
        self.service_tier: ServiceTier | None = service_tier
        self.prompt_cache_key: str | None = prompt_cache_key
        self.url = f"{resolved_base}/responses"
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"{self.provider_name}:{self.url}:{scope}"
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
        self._client_supplies_auth = client is not None
        self._history_memo = WireHistoryMemo()

    @property
    def capabilities(self) -> "ModelCapabilities":
        """Return model capabilities advertised by this Responses provider."""
        return ModelCapabilities(
            structured_output=True,
            prompt_caching=True,
            multimodal=True,
            thinking=True,
            service_tiers=("flex", "standard", "priority"),
        )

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
        options: "GenerationOptions | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """Stream text, reasoning summaries, and completed tool calls from one Responses request."""
        effective_tier = (
            options.service_tier if options is not None and options.service_tier is not None else self.service_tier
        )
        validated_tier = validate_service_tier(effective_tier, _SUPPORTED_SERVICE_TIERS, type(self).__name__)

        payload: dict[str, Any] = {
            "model": self.model,
            "input": self._history(messages),
            "include": ["reasoning.encrypted_content"],
            "store": False,
            "stream": True,
        }
        if system_instruction:
            payload["instructions"] = system_instruction
        if options is not None and options.thinking_level is not None:
            reasoning_payload = dict(self.reasoning) if self.reasoning is not None else {}
            reasoning_payload["effort"] = options.thinking_level
            payload["reasoning"] = reasoning_payload
        elif self.reasoning is not None:
            payload["reasoning"] = self.reasoning
        if validated_tier is not None:
            payload["service_tier"] = _SERVICE_TIER_MAP[validated_tier]
        if options is not None and options.temperature is not None:
            payload["temperature"] = options.temperature
        if options is not None and options.max_tokens is not None:
            payload["max_output_tokens"] = options.max_tokens
        if options is not None and options.response_schema is not None:
            schema_name, unwrapped_schema = normalize_output_schema(options.response_schema)
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": unwrapped_schema,
                    "strict": True,
                }
            }
        effective_cache_key = (
            options.cache_key if options is not None and options.cache_key is not None else self.prompt_cache_key
        )
        if effective_cache_key is not None:
            payload["prompt_cache_key"] = effective_cache_key
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                    "strict": False,
                }
                for tool in tools
            ]

        state = _ResponsesDialectState()
        async for delta in self._transport.stream_deltas(
            self.url,
            headers=await self._auth_headers(),
            payload=payload,
            dialect="responses",
            state=state,
            incomplete_message="Responses did not complete successfully",
            replay_key=self.replay_key,
            model=self.model,
        ):
            yield delta

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    async def _auth_headers(self) -> "dict[str, str]":
        if not self.api_key:
            if self._client_supplies_auth:
                return {}
            msg = "OpenAI requires an API key"
            raise ValueError(msg)
        return {"Authorization": f"Bearer {self.api_key}"}

    def _history(self, messages: "Sequence[AgentMessage]") -> "list[dict[str, Any]]":
        items: list[dict[str, Any]] = []
        fragment, variant, build = self._history_memo.fragment, self.model, self._input_items
        for message in messages:
            items.extend(fragment(message, variant, build))
        return items

    def _input_items(self, message: "AgentMessage") -> "list[dict[str, Any]]":
        replay = message.provider_replay
        if (
            message.role == "assistant"
            and replay is not None
            and replay.provider_key == self.replay_key
            and replay.model == self.model
        ):
            raw_output = replay.state.get("output")
            if isinstance(raw_output, list):
                return raw_output
        if message.role == "tool":
            outputs: list[dict[str, Any]] = []
            for result in message.tool_results:
                if not result.call_id:
                    msg = "Responses tool output requires a call ID"
                    raise ValueError(msg)
                text = to_json({"error": result.error}) if result.is_error else to_json(result.content)
                outputs.append({"type": "function_call_output", "call_id": result.call_id, "output": text})
            return outputs
        items: list[dict[str, Any]] = []
        if message.parts:
            content_parts = [_encode_content_part(part) for part in message.iter_parts()]
            if content_parts:
                items.append({"role": message.role, "content": content_parts})
        elif message.content:
            items.append({"role": message.role, "content": message.content})
        items.extend(
            {
                "type": "function_call",
                "call_id": call.call_id,
                "name": call.name,
                "arguments": to_json(call.arguments),
            }
            for call in message.tool_calls
        )
        return items


class AzureOpenAIProvider(OpenAIProvider):
    """Stream Azure OpenAI v1 Responses using a deployment name and Azure credentials."""

    provider_name = "azure.ai.openai"

    def __init__(
        self,
        deployment: "str" = "gpt-6.2-sol",
        *,
        endpoint: "str | None" = None,
        api_key: "str | None" = None,
        token_provider: "Callable[[], str | Awaitable[str]] | None" = None,
        reasoning: "OpenAIReasoning | None" = None,
        service_tier: "ServiceTier | None" = None,
        prompt_cache_key: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the Azure OpenAI v1 Responses streaming adapter."""
        configured_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
        resolved_endpoint = endpoint or configured_endpoint
        if not resolved_endpoint:
            msg = "Azure OpenAI requires an endpoint"
            raise ValueError(msg)
        if api_key is not None and token_provider is not None:
            msg = "Use an Azure API key or an access-token provider"
            raise ValueError(msg)
        key = api_key
        if token_provider is None and key is None and configured_endpoint is not None:
            location = urlsplit(resolved_endpoint)
            if (
                location.scheme == "https"
                and (location.hostname or "").endswith(_AZURE_TRUSTED_SUFFIXES)
                and resolved_endpoint.rstrip("/").removesuffix("/openai/v1")
                == configured_endpoint.rstrip("/").removesuffix("/openai/v1")
            ):
                key = os.getenv("AZURE_OPENAI_API_KEY")
        base_url = resolved_endpoint.rstrip("/")
        if not base_url.endswith("/openai/v1"):
            base_url += "/openai/v1"
        super().__init__(
            deployment,
            api_key=key or "",
            base_url=base_url,
            reasoning=reasoning,
            service_tier=service_tier,
            prompt_cache_key=prompt_cache_key,
            client=client,
            replay_scope=replay_scope,
            max_frame_bytes=max_frame_bytes,
        )
        self.token_provider = token_provider

    async def _auth_headers(self) -> "dict[str, str]":
        if self.token_provider is not None:
            token = self.token_provider()
            access_token = await token if isawaitable(token) else token
            if not access_token:
                msg = "Azure OpenAI access-token provider returned no token"
                raise ValueError(msg)
            return {"Authorization": f"Bearer {access_token}"}
        if not self.api_key:
            if self._client_supplies_auth:
                return {}
            msg = "Azure OpenAI requires an API key or an access-token provider"
            raise ValueError(msg)
        return {"api-key": self.api_key}


class _ResponsesDialectState:
    """Incremental SSE parser for OpenAI Responses API streams."""

    __slots__ = ("_items", "_published", "_summary", "reads_error_body")

    def __init__(self) -> "None":
        self.reads_error_body = True
        self._items: dict[int, Any] = {}
        self._published: list[str] = []
        self._summary: ProviderStreamSummary | None = None

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        if data == b"[DONE]":
            return True
        parsed = decode_json_object(data, _STREAM_ERROR)
        raw_kind = parsed.get("type")
        kind = raw_kind if isinstance(raw_kind, str) else (event or "")

        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            delta = parsed.get("delta")
            if isinstance(delta, str) and delta:
                self._published.append(delta)
                out.append(ModelDelta(event_type="delta", text=delta))
        elif kind == "response.reasoning_summary_text.delta":
            delta = parsed.get("delta")
            if isinstance(delta, str) and delta:
                out.append(ModelDelta(event_type="thought", text=delta, thought=delta))
        elif kind == "response.output_item.done":
            index = parsed.get("output_index")
            if type(index) is not int:
                raise ProviderStreamError(_STREAM_ERROR)
            self._items[index] = parsed.get("item")
        elif kind == "error":
            mapped_status = _resolve_error_status(parsed)
            if mapped_status is not None:
                raise ProviderHTTPError(mapped_status)
            raise ProviderStreamError(_STREAM_ERROR)
        elif kind in _TERMINAL_EVENTS:
            self._summary = self._build_terminal(kind, parsed.get("response"), out)
            return True
        return False

    def finish(self) -> "ProviderStreamSummary":
        if self._summary is None:
            msg = "Responses stream ended without a terminal event"
            raise ProviderStreamError(msg)
        return self._summary

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        if status_code == _HTTP_OVERLOADED:
            return _HTTP_OVERLOADED
        if not body:
            return None
        try:
            parsed = decode_json_object(body, _STREAM_ERROR)
        except ProviderStreamError:
            return None
        return _resolve_error_status(parsed)

    def _build_terminal(
        self,
        kind: "str",
        raw_response: "Any",
        out: "list[ModelDelta]",
    ) -> "ProviderStreamSummary":
        response = raw_response if isinstance(raw_response, dict) else {}
        raw_status = response.get("status")
        status = raw_status if isinstance(raw_status, str) and raw_status else kind.rsplit(".", 1)[-1]
        usage = _extract_usage(response.get("usage"))
        raw_model = response.get("model")
        model = raw_model if isinstance(raw_model, str) else None

        if kind != "response.completed" or status != "completed":
            return ProviderStreamSummary(
                finish_reason=status,
                response_model=model,
                usage=usage,
                complete=False,
            )

        raw_output = response.get("output")
        if raw_output is None:
            output = [self._items[key] for key in sorted(self._items)]
        elif isinstance(raw_output, list):
            output = _restore_reasoning(raw_output, self._items)
        else:
            raise ProviderStreamError(_STREAM_ERROR)

        calls = tuple(
            _parse_tool_call(item) for item in output if isinstance(item, dict) and item.get("type") == "function_call"
        )
        seen_ids: set[str] = set()
        for call in calls:
            if call.call_id in seen_ids:
                msg = "Responses returned duplicate tool call IDs"
                raise ProviderStreamError(msg)
            seen_ids.add(call.call_id)
        published_text = "".join(self._published)
        confirmed = _output_text(output)
        if (confirmed or published_text) and not confirmed.startswith(published_text):
            msg = "Responses terminal text differs from streamed text"
            raise ProviderStreamError(msg)
        if len(confirmed) > len(published_text):
            out.append(ModelDelta(event_type="delta", text=confirmed[len(published_text) :]))

        return ProviderStreamSummary(
            finish_reason="tool_calls" if calls else status,
            response_model=model,
            usage=usage,
            complete=True,
            tool_calls=calls,
            replay={"output": output} if output else None,
        )


def _extract_usage(raw_usage: "Any") -> "ProviderUsage | None":
    if not isinstance(raw_usage, dict):
        return None
    input_tokens = non_negative_int(raw_usage.get("input_tokens"))
    output_tokens = non_negative_int(raw_usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    out_details = raw_usage.get("output_tokens_details")
    in_details = raw_usage.get("input_tokens_details")
    reasoning = non_negative_int(out_details.get("reasoning_tokens")) if isinstance(out_details, dict) else None
    cached = non_negative_int(in_details.get("cached_tokens")) if isinstance(in_details, dict) else None
    reasoning_count = reasoning or 0
    return ProviderUsage(
        input_tokens=input_tokens,
        output_tokens=max(0, output_tokens - reasoning_count),
        thought_tokens=reasoning or None,
        cached_input_tokens=cached or None,
    )


def _restore_reasoning(output: "list[Any]", completed: "dict[int, Any]") -> "list[Any]":
    restored: list[Any] = []
    for index, item in enumerate(output):
        done = completed.get(index)
        if (
            isinstance(item, dict)
            and isinstance(done, dict)
            and item.get("type") == "reasoning"
            and done.get("type") == "reasoning"
            and item.get("id") == done.get("id")
            and not item.get("encrypted_content")
            and done.get("encrypted_content")
        ):
            updated = dict(item)
            updated["encrypted_content"] = done["encrypted_content"]
            restored.append(updated)
        else:
            restored.append(item)
    return restored


def _output_text(items: "list[Any]") -> "str":
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        contents = item.get("content")
        if not isinstance(contents, list):
            continue
        for content in contents:
            if not isinstance(content, dict):
                continue
            ctype = content.get("type")
            if ctype == "output_text" and isinstance(content.get("text"), str):
                parts.append(content["text"])
            elif ctype == "refusal" and isinstance(content.get("refusal"), str):
                parts.append(content["refusal"])
    return "".join(parts)


def _parse_tool_call(item: "dict[str, Any]") -> "ProviderToolCall":
    if "status" in item and item["status"] != "completed":
        msg = "Responses returned an incomplete function call"
        raise ProviderStreamError(msg)
    call_id = item.get("call_id")
    name = item.get("name")
    raw_arguments = item.get("arguments")
    if (
        not isinstance(call_id, str)
        or not call_id
        or not isinstance(name, str)
        or not name
        or not isinstance(raw_arguments, str)
    ):
        msg = "Responses returned an invalid function call"
        raise ProviderStreamError(msg)
    parsed = decode_json_object(raw_arguments, "Responses function arguments must be a JSON object")
    return ProviderToolCall(call_id=call_id, name=name, arguments=parsed)


def _encode_content_part(part: "ContentPart") -> "dict[str, Any]":
    if part.type == "text":
        return {"type": "input_text", "text": part.text or ""}
    if part.type == "bytes":
        if part.data is None:
            msg = "OpenAI bytes content part requires binary data"
            raise ValueError(msg)
        if not isinstance(part.mime_type, str) or not part.mime_type.strip():
            msg = "OpenAI bytes content part requires a non-empty mime_type"
            raise ValueError(msg)
        encoded = base64.b64encode(part.data).decode("ascii")
        return {"type": "input_image", "image_url": f"data:{part.mime_type};base64,{encoded}"}
    if not isinstance(part.uri, str) or not part.uri.strip():
        msg = "OpenAI uri content part requires a non-empty uri"
        raise ValueError(msg)
    return {"type": "input_image", "image_url": part.uri}


def _resolve_error_status(payload: "dict[str, Any]") -> "int | None":
    error = payload.get("error")
    candidates = (error, payload) if isinstance(error, dict) else (payload,)
    for candidate in candidates:
        raw_status = candidate.get("status")
        if type(raw_status) is int and raw_status in {429, _HTTP_OVERLOADED}:
            return raw_status
        for field_name in ("code", "type"):
            raw_code = candidate.get(field_name)
            if isinstance(raw_code, str) and (mapped := _ERROR_STATUS_MAP.get(raw_code.lower())) is not None:
                return mapped
    return None

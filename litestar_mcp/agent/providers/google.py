"""Zero-SDK Gemini Developer API, Vertex AI, and Interactions API provider over ``httpx2``."""

import base64
import os
import secrets
from collections.abc import Mapping
from inspect import isawaitable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

import anyio.to_thread

from litestar_mcp.agent.models import VALID_SERVICE_TIERS, ModelCapabilities, ModelDelta
from litestar_mcp.agent.providers._history import WireHistoryMemo
from litestar_mcp.agent.providers._http import (
    DEFAULT_MAX_FRAME_BYTES,
    ProviderHTTPError,
    ProviderStreamError,
    ProviderStreamSummary,
    ProviderToolCall,
    ProviderTransport,
    ProviderUsage,
    _usage_delta,
    collect_system_text,
    decode_json_object,
    non_negative_int,
)
from litestar_mcp.agent.spec import ProviderReplay
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.schema_builder import type_to_json_schema, unwrap_root_object_schema
from litestar_mcp.core.serialization import to_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.models import GenerationOptions, ServiceTier
    from litestar_mcp.agent.spec import AgentMessage, ContentPart
    from litestar_mcp.core.tools import Tool, ToolResult

__all__ = ("GoogleProvider",)

_DEVELOPER_BASE_URL = "https://generativelanguage.googleapis.com"
_VERTEX_GLOBAL_BASE_URL = "https://aiplatform.googleapis.com"
_VERTEX_REP_LOCATIONS: "frozenset[str]" = frozenset({"us", "eu"})
_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_STREAM_ERROR = "Google returned a stream error"
_INCOMPLETE_MESSAGE = "Google did not complete generation successfully"
_COMPLETE_FINISH_REASONS: "frozenset[str]" = frozenset({"STOP", "MAX_TOKENS"})
_PASSTHROUGH_ERROR_STATUSES: "frozenset[int]" = frozenset({429, 500, 502, 503, 504, 529})
_ERROR_STATUS_MAP: "dict[str, int]" = {
    "DEADLINE_EXCEEDED": 504,
    "INTERNAL": 500,
    "OVERLOADED": 529,
    "RESOURCE_EXHAUSTED": 429,
    "UNAVAILABLE": 503,
}
_SERVICE_TIER_MAP: "dict[str, str]" = {
    "flex": "FLEX",
    "priority": "PRIORITY",
    "standard": "STANDARD",
}


class GoogleProvider:
    """Zero-SDK streaming and deferred-interactions adapter for Gemini Developer and Vertex AI APIs."""

    supports_generation_options = True

    def __init__(
        self,
        model: "str" = "gemini-4-hydrogen",
        *,
        api_key: "str | None" = None,
        vertexai: "bool" = False,
        project: "str | None" = None,
        location: "str | None" = None,
        base_url: "str | None" = None,
        token_provider: "Callable[[], str | Awaitable[str]] | None" = None,
        service_tier: "ServiceTier | None" = None,
        cached_content: "str | None" = None,
        thinking_budget: "int | None" = None,
        thinking_level: "str | None" = None,
        include_thoughts: "bool | None" = None,
        temperature: "float | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the zero-SDK Google Gemini and Vertex AI provider."""
        if service_tier is not None and service_tier not in VALID_SERVICE_TIERS:
            msg = f"Invalid service_tier {service_tier!r}; expected one of {sorted(VALID_SERVICE_TIERS)}"
            raise ValueError(msg)
        if thinking_budget is not None and (isinstance(thinking_budget, bool) or thinking_budget < 0):
            msg = f"thinking_budget must be a non-negative integer, got {thinking_budget!r}"
            raise ValueError(msg)

        self.model = model
        self.vertexai = vertexai
        self.project = project if project is not None else (os.getenv("GOOGLE_CLOUD_PROJECT") if vertexai else None)
        self.location = location if location is not None else (os.getenv("GOOGLE_CLOUD_LOCATION") if vertexai else None)
        self._has_custom_base_url = base_url is not None
        if base_url is not None:
            self.base_url = base_url.rstrip("/")
        elif vertexai:
            self.base_url = _resolve_vertex_base_url(self.location) if self.location else ""
        else:
            self.base_url = _DEVELOPER_BASE_URL

        self.api_key: str | None = (
            api_key
            if api_key is not None
            else (
                (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
                if not vertexai and base_url is None
                else None
            )
        )
        self.token_provider = token_provider
        self.service_tier: ServiceTier | None = service_tier
        self.cached_content = cached_content
        self.thinking_budget = thinking_budget
        self.thinking_level = thinking_level
        self.include_thoughts = include_thoughts
        self.temperature = temperature
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
        self._client_supplies_auth = client is not None
        self._history_memo = WireHistoryMemo()
        self.url = self._compute_stream_url()
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"{self.provider_name}:{self.url or self.base_url}:{scope}"

    @property
    def provider_name(self) -> "str":
        """Return canonical OpenTelemetry provider name."""
        return "gcp.vertex_ai" if self.vertexai else "gcp.gemini"

    @property
    def capabilities(self) -> "ModelCapabilities":
        """Return model capabilities advertised by ``GoogleProvider``."""
        return ModelCapabilities(
            structured_output=True,
            prompt_caching=True,
            multimodal=True,
            thinking=True,
            service_tiers=("flex", "standard", "priority", "deferred"),
        )

    async def __aenter__(self) -> "Self":
        """Enter the asynchronous context manager."""
        return self

    async def __aexit__(self, *args: "object") -> "None":
        """Close the internally owned HTTP client on context exit."""
        await self.aclose()

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """Stream a Developer API / Vertex AI turn or run non-streaming deferred interactions."""
        effective_tier = (
            options.service_tier if options is not None and options.service_tier is not None else self.service_tier
        )
        if effective_tier is not None and effective_tier not in VALID_SERVICE_TIERS:
            msg = f"Invalid service_tier {effective_tier!r}; expected one of {sorted(VALID_SERVICE_TIERS)}"
            raise ValueError(msg)

        is_streaming = options is None or options.stream is not False
        if effective_tier == "deferred" and is_streaming:
            msg = "service_tier='deferred' cannot be combined with streaming; pass stream=False"
            raise ValueError(msg)

        if effective_tier == "deferred":
            interaction = await self.create_interaction(
                system_instruction=system_instruction,
                messages=messages,
                tools=tools,
                options=options,
            )
            for delta in self._decode_interaction_deltas(interaction):
                yield delta
            return

        self._validate_vertex_config()
        headers = await self._auth_headers()
        payload = self._build_generate_payload(
            system_instruction=system_instruction,
            messages=messages,
            tools=tools,
            options=options,
            effective_tier=effective_tier,
        )
        state = _GoogleDialectState()
        if not is_streaming:
            raw = await self._transport.post_json(
                self._generate_url(),
                headers=headers,
                payload=payload,
                error_message="Google returned invalid JSON",
            )
            deltas: list[ModelDelta] = []
            state.consume_payload(raw, deltas)
            for delta in deltas:
                yield delta
            summary = state.finish()
            replay = (
                ProviderReplay(provider_key=self.replay_key, model=self.model, state=summary.replay)
                if summary.replay is not None
                else None
            )
            yield _usage_delta(summary, replay)
            if not summary.complete:
                raise ProviderStreamError(_INCOMPLETE_MESSAGE)
            for call in summary.tool_calls:
                yield ModelDelta(
                    event_type="tool_call",
                    call_id=call.call_id,
                    tool_name=call.name,
                    arguments=call.arguments,
                )
            return

        async for delta in self._transport.stream_deltas(
            self._stream_url(),
            headers=headers,
            payload=payload,
            dialect="google",
            state=state,
            incomplete_message=_INCOMPLETE_MESSAGE,
            replay_key=self.replay_key,
            model=self.model,
        ):
            yield delta

    async def create_interaction(
        self,
        *,
        system_instruction: "str | None" = None,
        messages: "Sequence[AgentMessage]" = (),
        tools: "Sequence[Tool]" = (),
        options: "GenerationOptions | None" = None,
        background: "bool | None" = None,
        previous_interaction_id: "str | None" = None,
        input_data: "Any | None" = None,
    ) -> "dict[str, Any]":
        """Create a Gemini Interactions API resource over ``ProviderTransport.post_json``."""
        self._validate_vertex_config()
        headers = await self._auth_headers()
        payload = self._build_interaction_payload(
            system_instruction=system_instruction,
            messages=messages,
            tools=tools,
            options=options,
            background=background,
            previous_interaction_id=previous_interaction_id,
            input_data=input_data,
        )
        return await self._transport.post_json(
            self._interactions_url(),
            headers=headers,
            payload=payload,
            error_message="Google Interactions API returned invalid JSON",
        )

    async def get_interaction(self, interaction_id: "str") -> "dict[str, Any]":
        """Retrieve a Gemini Interactions API resource by ID over ``ProviderTransport.get_json``."""
        if not interaction_id or not interaction_id.strip():
            msg = "interaction_id must be a non-empty string"
            raise ValueError(msg)
        self._validate_vertex_config()
        headers = await self._auth_headers()
        url = f"{self._interactions_url()}/{quote(interaction_id, safe='')}"
        return await self._transport.get_json(
            url,
            headers=headers,
            error_message="Google Interactions API returned invalid JSON",
        )

    def _model_id(self) -> "str":
        return self.model.removeprefix("models/")

    def _compute_stream_url(self) -> "str":
        model_id = quote(self._model_id(), safe="")
        if not self.vertexai:
            return f"{self.base_url}/v1beta/models/{model_id}:streamGenerateContent?alt=sse"
        if self.project and self.location and self.base_url:
            project_id = quote(self.project, safe="")
            location_id = quote(self.location, safe="")
            return (
                f"{self.base_url}/v1/projects/{project_id}/locations/{location_id}"
                f"/publishers/google/models/{model_id}:streamGenerateContent?alt=sse"
            )
        if self._has_custom_base_url:
            return f"{self.base_url}/v1/publishers/google/models/{model_id}:streamGenerateContent?alt=sse"
        return ""

    def _stream_url(self) -> "str":
        self._validate_vertex_config()
        return self._compute_stream_url()

    def _generate_url(self) -> "str":
        return self._stream_url().replace(":streamGenerateContent?alt=sse", ":generateContent")

    def _interactions_url(self) -> "str":
        self._validate_vertex_config()
        if not self.vertexai:
            return f"{self.base_url}/v1beta/interactions"
        if self.project and self.location:
            project_id = quote(self.project, safe="")
            location_id = quote(self.location, safe="")
            return f"{self.base_url}/v1beta1/projects/{project_id}/locations/{location_id}/interactions"
        return f"{self.base_url}/v1beta1/interactions"

    def _validate_vertex_config(self) -> "None":
        if self.vertexai and not self._has_custom_base_url and (not self.project or not self.location):
            msg = "Vertex AI GoogleProvider requires project and location unless base_url is supplied"
            raise ValueError(msg)

    async def _auth_headers(self) -> "dict[str, str]":
        if self.vertexai:
            if self.token_provider is not None:
                token_or_coro = self.token_provider()
                access_token = await token_or_coro if isawaitable(token_or_coro) else token_or_coro
                if not access_token:
                    msg = "Vertex AI token_provider returned an empty token"
                    raise ValueError(msg)
                return {"Authorization": f"Bearer {access_token}"}
            if self.api_key:
                return {"x-goog-api-key": self.api_key}
            if self._client_supplies_auth:
                return {}
            if self._has_custom_base_url:
                msg = "Vertex AI GoogleProvider requires token_provider, api_key, or client when base_url is customized"
                raise ValueError(msg)
            access_token = await self._resolve_adc_token()
            return {"Authorization": f"Bearer {access_token}"}

        if self.api_key:
            return {"x-goog-api-key": self.api_key}
        if self._client_supplies_auth:
            return {}
        msg = "Google Gemini API requires an API key"
        raise ValueError(msg)

    async def _resolve_adc_token(self) -> "str":
        try:
            import google.auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
        except ImportError as exc:
            raise MissingDependencyError(package="google-auth", extra="google-genai") from exc

        return await anyio.to_thread.run_sync(_fetch_adc_token, google.auth, GoogleAuthRequest)

    def _build_generate_payload(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None",
        effective_tier: "ServiceTier | None",
    ) -> "dict[str, Any]":
        system_texts, contents = self._build_contents(messages)
        payload: dict[str, Any] = {"contents": contents}
        instruction_parts = [part for part in (system_instruction, *system_texts) if part]
        if instruction_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(instruction_parts)}]}

        if tools:
            payload["tools"] = [{"functionDeclarations": [_build_function_declaration(t) for t in tools]}]

        generation_config = self._build_generation_config(options)
        if generation_config:
            payload["generationConfig"] = generation_config

        use_cache = options is None or options.prompt_caching is not False
        cached_content = (
            options.cache_key if options is not None and options.cache_key is not None else self.cached_content
        )
        if use_cache and cached_content:
            payload["cachedContent"] = cached_content

        if effective_tier is not None:
            mapped_tier = _SERVICE_TIER_MAP.get(effective_tier)
            if mapped_tier is not None:
                payload["serviceTier"] = mapped_tier

        return payload

    def _build_generation_config(self, options: "GenerationOptions | None") -> "dict[str, Any]":
        config: dict[str, Any] = {}
        temperature = (
            options.temperature if options is not None and options.temperature is not None else self.temperature
        )
        if temperature is not None:
            config["temperature"] = temperature
        if options is not None and options.max_tokens is not None:
            config["maxOutputTokens"] = options.max_tokens
        if options is not None and options.response_schema is not None:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = _resolve_response_schema(options.response_schema)

        thinking_budget = (
            options.thinking_budget
            if options is not None and options.thinking_budget is not None
            else self.thinking_budget
        )
        thinking_level = (
            options.thinking_level
            if options is not None and options.thinking_level is not None
            else self.thinking_level
        )
        include_thoughts = (
            options.include_thoughts
            if options is not None and options.include_thoughts is not None
            else self.include_thoughts
        )
        thinking_config: dict[str, Any] = {}
        if thinking_budget is not None:
            thinking_config["thinkingBudget"] = thinking_budget
        if thinking_level is not None:
            thinking_config["thinkingLevel"] = thinking_level
        if include_thoughts is not None:
            thinking_config["includeThoughts"] = include_thoughts
        if thinking_config:
            config["thinkingConfig"] = thinking_config
        return config

    def _build_interaction_payload(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None",
        background: "bool | None",
        previous_interaction_id: "str | None",
        input_data: "Any | None",
    ) -> "dict[str, Any]":
        system_texts, turns = _build_interactions_input(messages)
        payload: dict[str, Any] = {
            "model": self._model_id(),
            "input": input_data if input_data is not None else turns,
        }
        instruction_parts = [part for part in (system_instruction, *system_texts) if part]
        if instruction_parts:
            payload["system_instruction"] = "\n\n".join(instruction_parts)
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.input_schema,
                }
                for t in tools
            ]
        gen_config = self._build_interaction_generation_config(options)
        if gen_config:
            payload["generation_config"] = gen_config
        if options is not None and options.response_schema is not None:
            payload["response_mime_type"] = "application/json"
            payload["response_format"] = _resolve_response_schema(options.response_schema)
        effective_tier = (
            options.service_tier if options is not None and options.service_tier is not None else self.service_tier
        )
        if effective_tier is not None:
            payload["service_tier"] = effective_tier
        if background is not None:
            payload["background"] = background
        elif effective_tier == "deferred":
            payload["background"] = True
        if previous_interaction_id is not None:
            payload["previous_interaction_id"] = previous_interaction_id
        return payload

    def _build_interaction_generation_config(self, options: "GenerationOptions | None") -> "dict[str, Any]":
        config: dict[str, Any] = {}
        temperature = (
            options.temperature if options is not None and options.temperature is not None else self.temperature
        )
        if temperature is not None:
            config["temperature"] = temperature
        if options is not None and options.max_tokens is not None:
            config["max_output_tokens"] = options.max_tokens
        thinking_level = (
            options.thinking_level
            if options is not None and options.thinking_level is not None
            else self.thinking_level
        )
        if thinking_level is not None:
            config["thinking_level"] = thinking_level
        thinking_budget = (
            options.thinking_budget
            if options is not None and options.thinking_budget is not None
            else self.thinking_budget
        )
        if thinking_budget is not None:
            config["thinking_budget"] = thinking_budget
        return config

    def _build_contents(self, messages: "Sequence[AgentMessage]") -> "tuple[list[str], list[dict[str, Any]]]":
        system_texts: list[str] = []
        contents: list[dict[str, Any]] = []
        provider_ids: dict[str, str | None] = {}
        fragment = self._history_memo.fragment

        for message in messages:
            if message.role == "system":
                text = collect_system_text(message)
                if text:
                    system_texts.append(text)
                continue

            if message.role == "tool":
                parts = [_encode_tool_result_part(result, provider_ids) for result in message.tool_results]
                _append_role_parts(contents, "user", parts)
                continue

            replay = message.provider_replay
            if (
                message.role == "assistant"
                and replay is not None
                and replay.provider_key == self.replay_key
                and replay.model == self.model
            ):
                raw_parts = replay.state.get("parts")
                if isinstance(raw_parts, list):
                    _register_replay_call_ids(replay.state, raw_parts, message.tool_calls, provider_ids)
                    _append_role_parts(contents, "model", [dict(p) for p in raw_parts if isinstance(p, dict)])
                    continue

            role = "model" if message.role == "assistant" else "user"
            parts, call_ids = fragment(message, self.model, _encode_message_parts)
            provider_ids.update(call_ids)
            _append_role_parts(contents, role, [dict(p) for p in parts])

        return system_texts, contents

    def _decode_interaction_deltas(self, interaction: "dict[str, Any]") -> "list[ModelDelta]":
        deltas: list[ModelDelta] = []
        tool_calls: list[ProviderToolCall] = []
        seen_ids: set[str] = set()
        outputs = interaction.get("outputs")
        if isinstance(outputs, list):
            for item in outputs:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type == "thought":
                    thought_text = _extract_interaction_text(item)
                    if thought_text:
                        deltas.append(ModelDelta(event_type="thought", text=thought_text, thought=thought_text))
                elif item_type == "text":
                    text_val = item.get("text")
                    if isinstance(text_val, str) and text_val:
                        deltas.append(ModelDelta(event_type="delta", text=text_val))
                elif item_type == "function_call":
                    call = _parse_interaction_tool_call(item)
                    if call.call_id in seen_ids:
                        msg = "Google Interactions API returned duplicate tool call IDs"
                        raise ProviderStreamError(msg)
                    seen_ids.add(call.call_id)
                    tool_calls.append(call)
        elif isinstance(interaction.get("candidates"), list):
            state = _GoogleDialectState()
            state.consume_payload(interaction, deltas)
            summary = state.finish()
            replay = (
                ProviderReplay(provider_key=self.replay_key, model=self.model, state=summary.replay)
                if summary.replay is not None
                else None
            )
            deltas.append(_usage_delta(summary, replay))
            deltas.extend(
                ModelDelta(
                    event_type="tool_call",
                    call_id=call.call_id,
                    tool_name=call.name,
                    arguments=call.arguments,
                )
                for call in summary.tool_calls
            )
            return deltas

        usage = _extract_interaction_usage(interaction.get("usage") or interaction.get("usageMetadata"))
        raw_model = interaction.get("model")
        response_model = raw_model if isinstance(raw_model, str) and raw_model else self.model
        raw_status = interaction.get("status")
        finish_reason = raw_status if isinstance(raw_status, str) and raw_status else None
        interaction_id = interaction.get("id") if isinstance(interaction.get("id"), str) else None
        replay_state: dict[str, Any] = {}
        if interaction_id is not None:
            replay_state["interaction_id"] = interaction_id
        if isinstance(outputs, list):
            replay_state["outputs"] = outputs
        replay = (
            ProviderReplay(provider_key=self.replay_key, model=self.model, state=replay_state) if replay_state else None
        )
        deltas.append(
            ModelDelta(
                event_type="usage",
                prompt_tokens=usage.input_tokens if usage is not None else None,
                completion_tokens=usage.output_tokens if usage is not None else None,
                thought_tokens=usage.thought_tokens if usage is not None else None,
                cached_input_tokens=usage.cached_input_tokens if usage is not None else None,
                response_model=response_model,
                finish_reason=finish_reason,
                provider_replay=replay,
            )
        )
        deltas.extend(
            ModelDelta(
                event_type="tool_call",
                call_id=call.call_id,
                tool_name=call.name,
                arguments=call.arguments,
            )
            for call in tool_calls
        )
        return deltas


class _GoogleDialectState:
    """Incremental SSE and JSON response parser for Gemini ``generateContent`` streams."""

    __slots__ = (
        "_call_id_map",
        "_finish_reason",
        "_model",
        "_replay_parts",
        "_seen_call_ids",
        "_tool_calls",
        "_usage",
        "reads_error_body",
    )

    def __init__(self) -> "None":
        self.reads_error_body = True
        self._model: str | None = None
        self._finish_reason: str | None = None
        self._usage: ProviderUsage | None = None
        self._tool_calls: list[ProviderToolCall] = []
        self._seen_call_ids: set[str] = set()
        self._call_id_map: dict[str, str] = {}
        self._replay_parts: list[dict[str, Any]] = []

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        if data == b"[DONE]":
            return True
        parsed = decode_json_object(data, _STREAM_ERROR)
        self.consume_payload(parsed, out)
        return False

    def consume_payload(self, parsed: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        error = parsed.get("error")
        if isinstance(error, dict):
            _raise_stream_error(error)

        raw_model = parsed.get("modelVersion") if isinstance(parsed.get("modelVersion"), str) else parsed.get("model")
        if isinstance(raw_model, str) and raw_model:
            self._model = raw_model

        raw_usage = (
            parsed.get("usageMetadata")
            if isinstance(parsed.get("usageMetadata"), dict)
            else parsed.get("usage_metadata")
        )
        if isinstance(raw_usage, dict):
            extracted = _extract_usage(raw_usage)
            if extracted is not None:
                self._usage = extracted

        candidates = parsed.get("candidates")
        if candidates is None:
            return
        if not isinstance(candidates, list):
            raise ProviderStreamError(_STREAM_ERROR)

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            finish_reason = candidate.get("finishReason")
            if isinstance(finish_reason, str) and finish_reason:
                self._finish_reason = finish_reason
            content = candidate.get("content")
            if not isinstance(content, dict):
                continue
            parts = content.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, dict):
                    self._consume_part(part, out)

    def finish(self) -> "ProviderStreamSummary":
        complete = self._finish_reason in _COMPLETE_FINISH_REASONS
        replay: dict[str, Any] | None = None
        if complete and (self._replay_parts or self._call_id_map):
            replay = {"parts": self._replay_parts}
            if self._call_id_map:
                replay["call_ids"] = self._call_id_map
        return ProviderStreamSummary(
            finish_reason=self._finish_reason,
            response_model=self._model,
            usage=self._usage,
            complete=complete,
            tool_calls=tuple(self._tool_calls) if complete else (),
            replay=replay,
        )

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        if status_code in _PASSTHROUGH_ERROR_STATUSES or not body:
            return None
        try:
            parsed = decode_json_object(body, _STREAM_ERROR)
        except ProviderStreamError:
            return None
        error = parsed.get("error")
        if isinstance(error, dict):
            status_name = error.get("status")
            if isinstance(status_name, str) and status_name in _ERROR_STATUS_MAP:
                return _ERROR_STATUS_MAP[status_name]
        return None

    def _consume_part(self, part: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        is_thought = part.get("thought") is True
        part_text = part.get("text")
        fn_call = part.get("functionCall")

        if is_thought and isinstance(part_text, str):
            if part_text:
                out.append(ModelDelta(event_type="thought", text=part_text, thought=part_text))
            self._append_replay_text_part(part, is_thought=True)
        elif isinstance(part_text, str) and fn_call is None:
            if part_text:
                out.append(ModelDelta(event_type="delta", text=part_text))
            self._append_replay_text_part(part, is_thought=False)
        elif fn_call is not None:
            if not isinstance(fn_call, dict):
                msg = "Google returned an invalid function call"
                raise ProviderStreamError(msg)
            name = fn_call.get("name")
            if not isinstance(name, str) or not name:
                msg = "Google returned an invalid function call"
                raise ProviderStreamError(msg)
            raw_args = fn_call.get("args")
            if raw_args is None:
                arguments: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                arguments = dict(raw_args)
            else:
                msg = "Google returned invalid function call arguments"
                raise ProviderStreamError(msg)
            raw_id = fn_call.get("id")
            wire_id = raw_id if isinstance(raw_id, str) and raw_id else None
            call_id = wire_id or uuid4().hex
            if call_id in self._seen_call_ids:
                msg = "Google returned duplicate tool call IDs"
                raise ProviderStreamError(msg)
            self._seen_call_ids.add(call_id)
            if wire_id is not None:
                self._call_id_map[call_id] = wire_id
            self._tool_calls.append(ProviderToolCall(call_id=call_id, name=name, arguments=arguments))
            self._replay_parts.append(dict(part))
        elif "thoughtSignature" in part:
            self._replay_parts.append(dict(part))

    def _append_replay_text_part(self, part: "dict[str, Any]", *, is_thought: "bool") -> "None":
        part_text = part.get("text")
        if not isinstance(part_text, str):
            return
        if (
            self._replay_parts
            and "functionCall" not in self._replay_parts[-1]
            and "thoughtSignature" not in self._replay_parts[-1]
            and isinstance(self._replay_parts[-1].get("text"), str)
            and (self._replay_parts[-1].get("thought") is True) == is_thought
        ):
            self._replay_parts[-1]["text"] += part_text
            if "thoughtSignature" in part:
                self._replay_parts[-1]["thoughtSignature"] = part["thoughtSignature"]
            return
        self._replay_parts.append(dict(part))


def _resolve_vertex_base_url(location: "str") -> "str":
    if location == "global":
        return _VERTEX_GLOBAL_BASE_URL
    if location in _VERTEX_REP_LOCATIONS:
        return f"https://aiplatform.{location}.rep.googleapis.com"
    return f"https://{location}-aiplatform.googleapis.com"


def _fetch_adc_token(google_auth: "Any", request_cls: "Any") -> "str":
    credentials, _ = google_auth.default(scopes=[_CLOUD_PLATFORM_SCOPE])
    if not credentials.valid or not credentials.token:
        credentials.refresh(request_cls())
    token = credentials.token
    if not isinstance(token, str) or not token:
        msg = "Google Application Default Credentials returned an empty access token"
        raise ValueError(msg)
    return token


def _resolve_response_schema(schema: "dict[str, Any] | type[Any]") -> "dict[str, Any]":
    if isinstance(schema, Mapping):
        return unwrap_root_object_schema(dict(schema))
    return unwrap_root_object_schema(type_to_json_schema(schema))


def _build_function_declaration(tool_item: "Tool") -> "dict[str, Any]":
    declaration: dict[str, Any] = {
        "name": tool_item.name,
        "description": tool_item.description or "",
    }
    params = tool_item.input_schema
    if isinstance(params, dict) and params.get("properties"):
        declaration["parametersJsonSchema"] = params
    return declaration


def _encode_content_part(part: "ContentPart") -> "dict[str, Any]":
    if part.type == "text":
        return {"text": part.text or ""}
    if part.type == "bytes":
        encoded = base64.b64encode(part.data or b"").decode("ascii")
        return {"inlineData": {"mimeType": part.mime_type, "data": encoded}}
    file_data: dict[str, Any] = {"fileUri": part.uri}
    if part.mime_type is not None:
        file_data["mimeType"] = part.mime_type
    return {"fileData": file_data}


def _encode_message_parts(message: "AgentMessage") -> "tuple[list[dict[str, Any]], dict[str, str | None]]":
    parts: list[dict[str, Any]] = [_encode_content_part(part) for part in message.iter_parts()]
    call_ids: dict[str, str | None] = {}
    for call in message.tool_calls:
        google_meta = call.provider_metadata.get("google") or {}
        raw_wire_id = google_meta.get("call_id")
        wire_id = raw_wire_id if isinstance(raw_wire_id, str) and raw_wire_id else None
        call_ids[call.call_id] = wire_id
        fn_call: dict[str, Any] = {
            "name": call.name,
            "args": dict(call.arguments),
        }
        if wire_id is not None:
            fn_call["id"] = wire_id
        call_part: dict[str, Any] = {"functionCall": fn_call}
        thought_sig = google_meta.get("thought_signature")
        if thought_sig is not None:
            if isinstance(thought_sig, bytes):
                thought_sig = base64.b64encode(thought_sig).decode("ascii")
            call_part["thoughtSignature"] = thought_sig
        parts.append(call_part)
    return parts, call_ids


def _register_replay_call_ids(
    state: "dict[str, Any]",
    raw_parts: "list[Any]",
    tool_calls: "Sequence[Any]",
    provider_ids: "dict[str, str | None]",
) -> "None":
    raw_map = state.get("call_ids")
    if isinstance(raw_map, dict):
        for cid, wid in raw_map.items():
            if isinstance(cid, str) and isinstance(wid, str) and wid:
                provider_ids[cid] = wid
    for part in raw_parts:
        if isinstance(part, dict):
            fn_call = part.get("functionCall")
            if isinstance(fn_call, dict):
                fc_id = fn_call.get("id")
                if isinstance(fc_id, str) and fc_id:
                    provider_ids[fc_id] = fc_id
    for call in tool_calls:
        if call.call_id not in provider_ids:
            google_meta = call.provider_metadata.get("google") or {}
            raw_wire_id = google_meta.get("call_id")
            if isinstance(raw_wire_id, str) and raw_wire_id:
                provider_ids[call.call_id] = raw_wire_id


def _encode_tool_result_part(result: "ToolResult", provider_ids: "dict[str, str | None]") -> "dict[str, Any]":
    response_payload = {"error": result.error or "Tool failed"} if result.is_error else {"result": result.content}
    fn_response: dict[str, Any] = {
        "name": result.name,
        "response": response_payload,
    }
    wire_id = provider_ids.get(result.call_id)
    if wire_id:
        fn_response["id"] = wire_id
    return {"functionResponse": fn_response}


def _append_role_parts(contents: "list[dict[str, Any]]", role: "str", parts: "list[dict[str, Any]]") -> "None":
    if not parts:
        return
    if contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def _build_interactions_input(messages: "Sequence[AgentMessage]") -> "tuple[list[str], list[dict[str, Any]]]":
    system_texts: list[str] = []
    turns: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            text = collect_system_text(message)
            if text:
                system_texts.append(text)
            continue
        if message.role == "tool":
            tool_items: list[dict[str, Any]] = [
                {
                    "type": "function_result",
                    "call_id": result.call_id,
                    "name": result.name,
                    "result": (
                        to_json({"error": result.error or "Tool failed"})
                        if result.is_error
                        else to_json(result.content)
                    ),
                }
                for result in message.tool_results
            ]
            if tool_items:
                turns.append({"role": "user", "content": tool_items})
            continue

        content_items: list[dict[str, Any]] = []
        for part in message.iter_parts():
            if part.type == "text":
                content_items.append({"type": "text", "text": part.text or ""})
            elif part.type == "bytes":
                encoded = base64.b64encode(part.data or b"").decode("ascii")
                content_items.append({"type": "data", "mime_type": part.mime_type, "data": encoded})
            else:
                item: dict[str, Any] = {"type": "uri", "uri": part.uri}
                if part.mime_type is not None:
                    item["mime_type"] = part.mime_type
                content_items.append(item)
        content_items.extend(
            {
                "type": "function_call",
                "id": call.call_id,
                "name": call.name,
                "arguments": dict(call.arguments),
            }
            for call in message.tool_calls
        )
        if content_items:
            role = "model" if message.role == "assistant" else "user"
            turns.append({"role": role, "content": content_items})
    return system_texts, turns


def _extract_interaction_text(item: "dict[str, Any]") -> "str":
    for key in ("text", "summary", "content"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _parse_interaction_tool_call(item: "dict[str, Any]") -> "ProviderToolCall":
    name = item.get("name")
    if not isinstance(name, str) or not name:
        msg = "Google Interactions API returned an invalid function call"
        raise ProviderStreamError(msg)
    raw_args = item.get("arguments")
    if raw_args is None:
        arguments: dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        arguments = dict(raw_args)
    else:
        msg = "Google Interactions API returned invalid function call arguments"
        raise ProviderStreamError(msg)
    raw_id = item.get("id")
    call_id = raw_id if isinstance(raw_id, str) and raw_id else uuid4().hex
    return ProviderToolCall(call_id=call_id, name=name, arguments=arguments)


def _extract_usage(raw_usage: "dict[str, Any]") -> "ProviderUsage | None":
    input_tokens = non_negative_int(
        raw_usage.get("promptTokenCount")
        if raw_usage.get("promptTokenCount") is not None
        else raw_usage.get("prompt_token_count")
    )
    if input_tokens is None:
        return None
    output_tokens = non_negative_int(
        raw_usage.get("candidatesTokenCount")
        if raw_usage.get("candidatesTokenCount") is not None
        else raw_usage.get("candidates_token_count")
    )
    thought_tokens = non_negative_int(
        raw_usage.get("thoughtsTokenCount")
        if raw_usage.get("thoughtsTokenCount") is not None
        else raw_usage.get("thoughts_token_count")
    )
    cached_tokens = non_negative_int(
        raw_usage.get("cachedContentTokenCount")
        if raw_usage.get("cachedContentTokenCount") is not None
        else raw_usage.get("cached_content_token_count")
    )
    return ProviderUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens if output_tokens is not None else 0,
        thought_tokens=thought_tokens,
        cached_input_tokens=cached_tokens,
    )


def _extract_interaction_usage(raw_usage: "Any") -> "ProviderUsage | None":
    if not isinstance(raw_usage, dict):
        return None
    if "promptTokenCount" in raw_usage or "prompt_token_count" in raw_usage:
        return _extract_usage(raw_usage)
    input_tokens = non_negative_int(
        raw_usage.get("total_input_tokens")
        if raw_usage.get("total_input_tokens") is not None
        else raw_usage.get("input_tokens")
    )
    if input_tokens is None:
        return None
    output_tokens = non_negative_int(
        raw_usage.get("total_output_tokens")
        if raw_usage.get("total_output_tokens") is not None
        else raw_usage.get("output_tokens")
    )
    thought_tokens = non_negative_int(
        raw_usage.get("total_thought_tokens")
        if raw_usage.get("total_thought_tokens") is not None
        else raw_usage.get("thought_tokens")
    )
    cached_tokens = non_negative_int(
        raw_usage.get("total_cached_tokens")
        if raw_usage.get("total_cached_tokens") is not None
        else raw_usage.get("cached_input_tokens")
    )
    return ProviderUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens if output_tokens is not None else 0,
        thought_tokens=thought_tokens,
        cached_input_tokens=cached_tokens,
    )


def _raise_stream_error(error: "dict[str, Any]") -> "None":
    code = error.get("code")
    if type(code) is int and code in _PASSTHROUGH_ERROR_STATUSES:
        raise ProviderHTTPError(code)
    status = error.get("status")
    if isinstance(status, str) and (mapped := _ERROR_STATUS_MAP.get(status)) is not None:
        raise ProviderHTTPError(mapped)
    raise ProviderStreamError(_STREAM_ERROR)

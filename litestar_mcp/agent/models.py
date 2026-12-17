"""Model client abstractions and Google GenAI SDK integration."""

import base64
import inspect
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

import httpx2
import msgspec

from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.schema_builder import type_to_json_schema, type_to_output_schema

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    from typing_extensions import Self

    from litestar_mcp.agent.spec import AgentMessage, ContentPart, ProviderReplay
    from litestar_mcp.core.tools import Tool

_HTTP_REQUEST_TIMEOUT = 408
ModelEventType = Literal["delta", "thought", "tool_call", "usage"]
ServiceTier = Literal["flex", "standard", "priority", "deferred"]
VALID_SERVICE_TIERS: "frozenset[str]" = frozenset({"flex", "standard", "priority", "deferred"})
"""Supported per-turn model service tiers."""
DEFAULT_FAILOVER_STATUSES: "frozenset[int]" = frozenset({429, 500, 502, 503, 504, 529})
"""HTTP status codes that trigger pre-delta failover in `FallbackModelProvider`."""

__all__ = (
    "DEFAULT_FAILOVER_STATUSES",
    "VALID_SERVICE_TIERS",
    "FallbackModelProvider",
    "GenerationOptions",
    "GoogleGenAIClient",
    "MockModelClient",
    "ModelCapabilities",
    "ModelClient",
    "ModelDelta",
    "ModelEventType",
    "ServiceTier",
    "stream_turn_with_options",
)


@dataclass(slots=True)
class ModelDelta:
    """Incremental chunk emitted by a ModelClient during an agent turn."""

    event_type: "ModelEventType"
    """Kind of incremental model event (`delta`, `thought`, `tool_call`, or `usage`)."""
    text: "str | None" = None
    """Incremental assistant text or thought content."""
    thought: "str | None" = None
    """Reasoning or thinking trace text when emitted by a thinking model."""
    tool_name: "str | None" = None
    """Name of the tool requested by the model for a `tool_call` event."""
    call_id: "str | None" = None
    """Unique identifier correlating a tool call with its result."""
    arguments: "dict[str, Any] | None" = None
    """Decoded JSON arguments mapping passed to the requested tool."""
    prompt_tokens: "int | None" = None
    """Input prompt token count reported in a `usage` event."""
    completion_tokens: "int | None" = None
    """Output completion token count reported in a `usage` event."""
    provider_metadata: "dict[str, dict[str, Any]]" = field(default_factory=dict)
    """Provider-specific metadata such as call identifiers and thought signatures."""
    thought_tokens: "int | None" = None
    """Reasoning token count reported in a `usage` event."""
    cached_input_tokens: "int | None" = None
    """Cached input token count reported in a `usage` event."""
    cache_write_input_tokens: "int | None" = None
    """Cache-creation input token count reported in a `usage` event."""
    response_model: "str | None" = None
    """Model identifier resolved by the provider in a `usage` event."""
    finish_reason: "str | None" = None
    """Terminal stop or finish reason reported by the provider in a `usage` event."""
    cost_usd: "float | None" = None
    """Request cost in USD reported by the provider in a `usage` event."""
    provider_replay: "ProviderReplay | None" = None
    """Optional opaque wire state for replay to the originating provider endpoint."""


class ModelCapabilities(msgspec.Struct, frozen=True, kw_only=True):
    """Immutable capability metadata advertised by a model client."""

    structured_output: "bool" = False
    """Whether the model client supports structured JSON output schemas."""
    prompt_caching: "bool" = False
    """Whether the model client supports provider prompt caching."""
    thinking: "bool" = False
    """Whether the model client supports explicit reasoning or thinking budgets."""
    multimodal: "bool" = False
    """Whether the model client supports multimodal input parts."""
    tool_calling: "bool" = True
    """Whether the model client supports function and tool calling."""
    streaming: "bool" = True
    """Whether the model client supports incremental streaming responses."""
    service_tiers: "tuple[ServiceTier, ...]" = ("standard",)
    """Ordered tuple of service tiers supported by the model client."""
    max_context_tokens: "int | None" = None
    """Optional maximum context window size in tokens."""


class GenerationOptions(msgspec.Struct, frozen=True, kw_only=True):
    """Per-turn model generation overrides passed to capable model clients."""

    service_tier: "ServiceTier | None" = None
    """Per-turn service tier override (`flex`, `standard`, `priority`, or `deferred`)."""
    temperature: "float | None" = None
    """Per-turn sampling temperature override."""
    max_tokens: "int | None" = None
    """Per-turn maximum output token limit."""
    response_schema: "dict[str, Any] | type[Any] | None" = None
    """Per-turn structured-output JSON schema mapping or `msgspec.Struct` type."""
    cache_key: "str | None" = None
    """Per-turn prompt-cache key or provider cached content identifier."""
    thinking_budget: "int | None" = None
    """Per-turn reasoning or thinking token budget."""
    thinking_level: "str | None" = None
    """Per-turn reasoning effort or thinking level."""
    include_thoughts: "bool | None" = None
    """Per-turn flag controlling whether thinking deltas are emitted."""
    stream: "bool | None" = None
    """Per-turn streaming toggle."""
    prompt_caching: "bool | None" = None
    """Per-turn prompt-caching toggle."""

    def __post_init__(self) -> "None":
        """Validate service tier, token limits, and boolean toggle overrides."""
        raw_tier: object = self.service_tier
        if raw_tier is not None and raw_tier not in VALID_SERVICE_TIERS:
            msg = f"Invalid service_tier {raw_tier!r}; expected one of {sorted(VALID_SERVICE_TIERS)}"
            raise ValueError(msg)

        raw_max_tokens: object = self.max_tokens
        if raw_max_tokens is not None and (
            isinstance(raw_max_tokens, bool) or not isinstance(raw_max_tokens, int) or raw_max_tokens <= 0
        ):
            msg = f"max_tokens must be a positive integer, got {raw_max_tokens!r}"
            raise ValueError(msg)

        raw_thinking_budget: object = self.thinking_budget
        if raw_thinking_budget is not None and (
            isinstance(raw_thinking_budget, bool) or not isinstance(raw_thinking_budget, int) or raw_thinking_budget < 0
        ):
            msg = f"thinking_budget must be a non-negative integer, got {raw_thinking_budget!r}"
            raise ValueError(msg)

        raw_stream: object = self.stream
        if raw_stream is not None and not isinstance(raw_stream, bool):
            msg = f"stream must be a boolean or None, got {raw_stream!r}"
            raise ValueError(msg)

        raw_prompt_caching: object = self.prompt_caching
        if raw_prompt_caching is not None and not isinstance(raw_prompt_caching, bool):
            msg = f"prompt_caching must be a boolean or None, got {raw_prompt_caching!r}"
            raise ValueError(msg)


@runtime_checkable
class ModelClient(Protocol):
    """Asynchronous protocol implemented by all LLM model adapters."""

    def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
    ) -> "AsyncIterator[ModelDelta]":
        """Stream an agent turn yielding text, thoughts, tool calls, and usage deltas."""
        ...


def _supports_options_parameter(client: "ModelClient") -> "bool":
    """Return True when `client.stream_turn` accepts an `options` keyword argument."""
    try:
        signature = inspect.signature(client.stream_turn)
    except (TypeError, ValueError):
        return False
    for param in signature.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "options" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def stream_turn_with_options(
    client: "ModelClient",
    *,
    system_instruction: "str | None",
    messages: "Sequence[AgentMessage]",
    tools: "Sequence[Tool]",
    options: "GenerationOptions | None" = None,
) -> "AsyncIterator[ModelDelta]":
    """Invoke `client.stream_turn`, passing `options` only when supported and provided."""
    kwargs: dict[str, Any] = {
        "system_instruction": system_instruction,
        "messages": messages,
        "tools": tools,
    }
    if options is not None and _supports_options_parameter(client):
        kwargs["options"] = options
    return client.stream_turn(**kwargs)


class MockModelClient:
    """Deterministic scriptable model client for fast offline unit tests."""

    def __init__(
        self,
        responses: "list[list[ModelDelta]] | None" = None,
        *,
        capabilities: "ModelCapabilities | None" = None,
    ) -> None:
        """Initialize mock client with optional response queue and capability metadata."""
        self.responses: list[list[ModelDelta]] = responses or []
        self.call_history: list[dict[str, Any]] = []
        self._capabilities: ModelCapabilities = capabilities or ModelCapabilities()

    @property
    def capabilities(self) -> "ModelCapabilities":
        """Return model capabilities advertised by this mock client."""
        return self._capabilities

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """Record turn inputs and yield queued scripted responses."""
        self.call_history.append(
            {
                "system_instruction": system_instruction,
                "messages": list(messages),
                "tools": list(tools),
                "options": options,
            }
        )
        if self.responses:
            for delta in self.responses.pop(0):
                yield delta


def _build_part(content_part: "ContentPart", types: "Any") -> "Any":
    """Convert a typed `ContentPart` into a Google GenAI `Part`."""
    part_type = content_part.type
    if part_type == "text":
        return types.Part(text=content_part.text)
    if part_type == "bytes":
        from_bytes = getattr(types.Part, "from_bytes", None)
        if callable(from_bytes):
            return from_bytes(data=content_part.data, mime_type=content_part.mime_type)
        blob_cls = getattr(types, "Blob", None)
        inline_data = (
            blob_cls(data=content_part.data, mime_type=content_part.mime_type)
            if blob_cls is not None
            else {"data": content_part.data, "mime_type": content_part.mime_type}
        )
        return types.Part(inline_data=inline_data)

    from_uri = getattr(types.Part, "from_uri", None)
    if callable(from_uri):
        uri_kwargs: dict[str, Any] = {"file_uri": content_part.uri}
        if content_part.mime_type is not None:
            uri_kwargs["mime_type"] = content_part.mime_type
        return from_uri(**uri_kwargs)
    file_data_cls = getattr(types, "FileData", None)
    file_data = (
        file_data_cls(file_uri=content_part.uri, mime_type=content_part.mime_type)
        if file_data_cls is not None
        else {"file_uri": content_part.uri, "mime_type": content_part.mime_type}
    )
    return types.Part(file_data=file_data)


def _build_contents(
    messages: "Sequence[AgentMessage]",
    types: "Any",
) -> "tuple[list[str], list[Any]]":
    """Translate history into Gemini contents, returning folded system texts and non-empty contents."""
    system_texts: list[str] = []
    contents: list[Any] = []
    provider_ids: dict[str, str | None] = {}

    for message in messages:
        if message.role == "system":
            system_texts.extend(
                content_part.text
                for content_part in message.iter_parts()
                if content_part.type == "text" and content_part.text
            )
            continue

        parts: list[Any] = []
        for content_part in message.iter_parts():
            if content_part.type == "text":
                if content_part.text:
                    parts.append(types.Part(text=content_part.text))
            else:
                parts.append(_build_part(content_part, types))

        for call in message.tool_calls:
            google = call.provider_metadata.get("google") or {}
            provider_ids[call.call_id] = google.get("call_id")
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(
                        id=google.get("call_id"),
                        name=call.name,
                        args=call.arguments,
                    ),
                    thought_signature=google.get("thought_signature"),
                )
            )

        for result in message.tool_results:
            response = {"error": result.content} if result.is_error else {"result": result.content}
            parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=provider_ids.get(result.call_id),
                        name=result.name,
                        response=response,
                    )
                )
            )

        if parts:
            role = "model" if message.role == "assistant" else "user"
            contents.append(types.Content(role=role, parts=parts))

    return system_texts, contents


def _normalize_finish_reason(raw_reason: "Any") -> "str | None":
    """Normalize a provider finish reason enum or string into a plain string."""
    if raw_reason is None:
        return None
    if isinstance(raw_reason, Enum):
        value = raw_reason.value
        return str(value) if value is not None else None
    if isinstance(raw_reason, str):
        return raw_reason or None
    return str(raw_reason)


def _config_supports_field(config_cls: "Any", field_name: "str") -> "bool":
    """Return True when a `GenerateContentConfig` class or test double accepts `field_name`."""
    model_fields = getattr(config_cls, "model_fields", None)
    if isinstance(model_fields, Mapping):
        return field_name in model_fields
    dataclass_fields = getattr(config_cls, "__dataclass_fields__", None)
    if isinstance(dataclass_fields, Mapping):
        return field_name in dataclass_fields
    try:
        signature = inspect.signature(config_cls)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD or param.name == field_name
        for param in signature.parameters.values()
    )


def _apply_service_tier_config(
    config_kwargs: "dict[str, Any]",
    config_cls: "Any",
    types: "Any",
    service_tier: "ServiceTier | None",
) -> "None":
    """Populate `service_tier` on `config_kwargs` when supported by `config_cls`."""
    if service_tier is None or not _config_supports_field(config_cls, "service_tier"):
        return
    tier_enum = getattr(types, "ServiceTier", None)
    if tier_enum is not None:
        try:
            config_kwargs["service_tier"] = tier_enum(service_tier)
        except (TypeError, ValueError):
            config_kwargs["service_tier"] = service_tier
    else:
        config_kwargs["service_tier"] = service_tier


def _apply_response_schema_config(
    config_kwargs: "dict[str, Any]",
    config_cls: "Any",
    types: "Any",
    response_schema: "Any | None",
) -> "None":
    """Populate structured-output schema and MIME type on `config_kwargs` when supported."""
    if response_schema is None:
        return
    resolved_schema, is_genai_schema = _resolve_response_schema(response_schema, types)
    if is_genai_schema:
        if _config_supports_field(config_cls, "response_schema"):
            config_kwargs["response_schema"] = resolved_schema
    elif _config_supports_field(config_cls, "response_json_schema"):
        config_kwargs["response_json_schema"] = resolved_schema
    elif _config_supports_field(config_cls, "response_schema"):
        config_kwargs["response_schema"] = resolved_schema
    if _config_supports_field(config_cls, "response_mime_type"):
        config_kwargs["response_mime_type"] = "application/json"


def _resolve_response_schema(response_schema: "Any", types: "Any") -> "tuple[Any, bool]":
    """Resolve a mapping, Python type, or `types.Schema` into a GenAI-compatible schema."""
    schema_cls = getattr(types, "Schema", None)
    if schema_cls is not None and isinstance(response_schema, schema_cls):
        return response_schema, True
    if isinstance(response_schema, Mapping):
        return dict(response_schema), False
    return type_to_output_schema(response_schema) or type_to_json_schema(response_schema), False


def _media_kind_for_mime(mime_type: "str | None") -> "str":
    """Map a MIME type to an Interactions API multimodal content discriminator."""
    if mime_type:
        if mime_type.startswith("image/"):
            return "image"
        if mime_type.startswith("audio/"):
            return "audio"
        if mime_type.startswith("video/"):
            return "video"
    return "document"


def _build_interaction_content_part(content_part: "ContentPart") -> "dict[str, Any]":
    """Translate a `ContentPart` into an Interactions API content block dictionary."""
    if content_part.type == "text":
        return {"type": "text", "text": content_part.text or ""}
    if content_part.type == "bytes":
        mime = content_part.mime_type or "application/octet-stream"
        encoded = base64.b64encode(content_part.data or b"").decode("ascii")
        return {"type": _media_kind_for_mime(mime), "data": encoded, "mime_type": mime}
    payload: dict[str, Any] = {"type": _media_kind_for_mime(content_part.mime_type), "uri": content_part.uri}
    if content_part.mime_type is not None:
        payload["mime_type"] = content_part.mime_type
    return payload


def _build_interaction_input(messages: "Sequence[AgentMessage]") -> "tuple[list[str], list[dict[str, Any]]]":
    """Translate conversation messages into Interactions API system texts and input steps."""
    system_texts: list[str] = []
    steps: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            system_texts.extend(
                content_part.text
                for content_part in message.iter_parts()
                if content_part.type == "text" and content_part.text
            )
            continue

        content_blocks = [
            _build_interaction_content_part(content_part)
            for content_part in message.iter_parts()
            if content_part.type != "text" or content_part.text
        ]
        if message.role == "assistant":
            if content_blocks:
                steps.append({"type": "model_output", "content": content_blocks})
            for call in message.tool_calls:
                google_meta = call.provider_metadata.get("google") or {}
                call_id = google_meta.get("call_id") or call.call_id
                steps.append(
                    {
                        "type": "function_call",
                        "id": call_id,
                        "name": call.name,
                        "arguments": dict(call.arguments),
                    }
                )
        elif message.role == "tool":
            if content_blocks:
                steps.append({"type": "user_input", "content": content_blocks})
            for result in message.tool_results:
                payload = {"error": result.content} if result.is_error else {"result": result.content}
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": result.call_id,
                        "name": result.name,
                        "result": payload,
                        "is_error": result.is_error,
                    }
                )
        elif content_blocks:
            steps.append({"type": "user_input", "content": content_blocks})
    return system_texts, steps


def _read_attr_or_key(obj: "Any", key: "str", default: "Any" = None) -> "Any":
    """Read `key` from either a mapping or an attribute-bearing object."""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_interaction_step(step: "Any") -> "list[ModelDelta]":
    """Convert a single Interactions API step into `ModelDelta` events."""
    step_type = _read_attr_or_key(step, "type")
    if step_type == "thought":
        summary = _read_attr_or_key(step, "summary") or []
        return [
            ModelDelta(event_type="thought", text=thought_text, thought=thought_text)
            for item in summary
            if isinstance((thought_text := _read_attr_or_key(item, "text")), str) and thought_text
        ]
    if step_type == "model_output":
        content_items = _read_attr_or_key(step, "content") or []
        return [
            ModelDelta(event_type="delta", text=item_text)
            for item in content_items
            if _read_attr_or_key(item, "type") == "text"
            and isinstance((item_text := _read_attr_or_key(item, "text")), str)
            and item_text
        ]
    if step_type == "function_call":
        raw_id = _read_attr_or_key(step, "id")
        return [
            ModelDelta(
                event_type="tool_call",
                tool_name=_read_attr_or_key(step, "name"),
                call_id=raw_id or uuid4().hex,
                arguments=dict(_read_attr_or_key(step, "arguments") or {}),
                provider_metadata={"google": {"call_id": raw_id, "thought_signature": None}},
            )
        ]
    return []


def _parse_interaction_outputs(outputs: "Sequence[Any]") -> "list[ModelDelta]":
    """Convert fallback Interactions API `outputs` entries into `ModelDelta` events."""
    deltas: list[ModelDelta] = []
    for output in outputs:
        output_type = _read_attr_or_key(output, "type")
        if output_type == "thought":
            thought_text = _read_attr_or_key(output, "text")
            if isinstance(thought_text, str) and thought_text:
                deltas.append(ModelDelta(event_type="thought", text=thought_text, thought=thought_text))
        elif output_type == "text":
            text = _read_attr_or_key(output, "text")
            if isinstance(text, str) and text:
                deltas.append(ModelDelta(event_type="delta", text=text))
        elif output_type == "function_call":
            raw_id = _read_attr_or_key(output, "id")
            deltas.append(
                ModelDelta(
                    event_type="tool_call",
                    tool_name=_read_attr_or_key(output, "name"),
                    call_id=raw_id or uuid4().hex,
                    arguments=dict(_read_attr_or_key(output, "arguments") or {}),
                    provider_metadata={"google": {"call_id": raw_id, "thought_signature": None}},
                )
            )
    return deltas


def _build_interaction_usage_delta(interaction: "Any", default_model: "str") -> "ModelDelta | None":
    """Extract terminal `usage` delta from an Interactions API response."""
    usage = _read_attr_or_key(interaction, "usage")
    status = _normalize_finish_reason(_read_attr_or_key(interaction, "status"))
    if usage is None and status is None:
        return None
    raw_model = _read_attr_or_key(interaction, "model")
    response_model = raw_model if isinstance(raw_model, str) and raw_model else default_model
    prompt_tokens = _read_attr_or_key(usage, "total_input_tokens") if usage is not None else None
    if prompt_tokens is None and usage is not None:
        prompt_tokens = _read_attr_or_key(usage, "prompt_token_count")
    completion_tokens = _read_attr_or_key(usage, "total_output_tokens") if usage is not None else None
    if completion_tokens is None and usage is not None:
        completion_tokens = _read_attr_or_key(usage, "candidates_token_count")
    thought_tokens = _read_attr_or_key(usage, "total_thought_tokens") if usage is not None else None
    if thought_tokens is None and usage is not None:
        thought_tokens = _read_attr_or_key(usage, "thoughts_token_count")
    cached_input_tokens = _read_attr_or_key(usage, "total_cached_tokens") if usage is not None else None
    if cached_input_tokens is None and usage is not None:
        cached_input_tokens = _read_attr_or_key(usage, "cached_content_token_count")
    return ModelDelta(
        event_type="usage",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        thought_tokens=thought_tokens,
        cached_input_tokens=cached_input_tokens,
        finish_reason=status,
        response_model=response_model,
    )


def _parse_interaction_deltas(interaction: "Any", default_model: "str") -> "list[ModelDelta]":
    """Convert an Interactions API response object into ordered `ModelDelta` events."""
    deltas: list[ModelDelta] = []
    for step in _read_attr_or_key(interaction, "steps") or []:
        deltas.extend(_parse_interaction_step(step))

    if not deltas:
        outputs = _read_attr_or_key(interaction, "outputs") or []
        deltas.extend(_parse_interaction_outputs(outputs))

    if not deltas:
        output_text = _read_attr_or_key(interaction, "output_text")
        if isinstance(output_text, str) and output_text:
            deltas.append(ModelDelta(event_type="delta", text=output_text))

    status = _normalize_finish_reason(_read_attr_or_key(interaction, "status"))
    if status != "completed" and not (status == "requires_action" and any(d.event_type == "tool_call" for d in deltas)):
        msg = f"Google interaction did not complete: {status}"
        raise ValueError(msg)
    usage_delta = _build_interaction_usage_delta(interaction, default_model)
    if usage_delta is not None:
        deltas.append(usage_delta)
    return deltas


def _build_function_declarations(tools: "Sequence[Tool]", types: "Any") -> "list[Any]":
    """Convert tools into Google GenAI FunctionDeclarations using parameters_json_schema."""
    declarations: list[Any] = []
    for t in tools:
        params = t.parameters
        if isinstance(params, dict) and params.get("properties"):
            declarations.append(
                types.FunctionDeclaration(
                    name=t.name,
                    description=t.description or "",
                    parameters_json_schema=params,
                )
            )
        else:
            declarations.append(
                types.FunctionDeclaration(
                    name=t.name,
                    description=t.description or "",
                )
            )
    return declarations


def _parse_part_deltas(part: "Any") -> "list[ModelDelta]":
    """Extract thought, text, and tool_call deltas from a single candidate part."""
    part_deltas: list[ModelDelta] = []
    thought_attr = getattr(part, "thought", False)
    part_text = getattr(part, "text", None)
    fn_call = getattr(part, "function_call", None)

    if thought_attr is True and isinstance(part_text, str) and part_text:
        part_deltas.append(ModelDelta(event_type="thought", text=part_text, thought=part_text))
    elif isinstance(thought_attr, str) and thought_attr:
        part_deltas.append(ModelDelta(event_type="thought", text=thought_attr, thought=thought_attr))
    elif isinstance(part_text, str) and part_text and fn_call is None:
        part_deltas.append(ModelDelta(event_type="delta", text=part_text))

    if fn_call is not None:
        call_id = getattr(fn_call, "id", None) or uuid4().hex
        thought_sig = getattr(part, "thought_signature", None)
        part_deltas.append(
            ModelDelta(
                event_type="tool_call",
                tool_name=fn_call.name,
                call_id=call_id,
                arguments=dict(fn_call.args or {}),
                provider_metadata={
                    "google": {
                        "call_id": getattr(fn_call, "id", None),
                        "thought_signature": thought_sig,
                    }
                },
            )
        )
    return part_deltas


def _parse_chunk_deltas(chunk: "Any") -> "tuple[list[ModelDelta], Any | None, str | None, str | None]":
    """Parse text, thoughts, and tool calls from a chunk, returning usage, finish reason, and model."""
    deltas: list[ModelDelta] = []
    candidates = getattr(chunk, "candidates", None) or []
    has_parts = False
    finish_reason: str | None = None

    for candidate in candidates:
        candidate_finish = _normalize_finish_reason(getattr(candidate, "finish_reason", None))
        if candidate_finish is not None:
            finish_reason = candidate_finish
        content = getattr(candidate, "content", None)
        if content is None:
            continue
        parts = getattr(content, "parts", None) or []
        for part in parts:
            has_parts = True
            deltas.extend(_parse_part_deltas(part))

    if not has_parts:
        chunk_text = getattr(chunk, "text", None)
        if isinstance(chunk_text, str) and chunk_text:
            deltas.append(ModelDelta(event_type="delta", text=chunk_text))

    usage = getattr(chunk, "usage_metadata", None)
    raw_model = getattr(chunk, "model_version", None)
    if not isinstance(raw_model, str) or not raw_model:
        raw_model = getattr(chunk, "model", None)
    response_model = raw_model if isinstance(raw_model, str) and raw_model else None
    return deltas, usage, finish_reason, response_model


class GoogleGenAIClient:
    """First-party Google GenAI model client wrapping google.genai with httpx2 support."""

    supports_generation_options = True

    def __init__(
        self,
        model: "str" = "gemini-4-hydrogen",
        *,
        api_key: "str | None" = None,
        vertexai: "bool | None" = None,
        project: "str | None" = None,
        location: "str | None" = None,
        thinking_budget: "int | None" = None,
        thinking_level: "str | None" = None,
        include_thoughts: "bool | None" = None,
        temperature: "float | None" = None,
        service_tier: "ServiceTier | None" = None,
        response_schema: "Any | None" = None,
        cached_content: "str | None" = None,
        http_client: "httpx2.AsyncClient | None" = None,
        http_options: "Any | None" = None,
        client: "Any | None" = None,
    ) -> "None":
        """Initialize Google GenAI client with configuration."""
        if service_tier is not None and service_tier not in VALID_SERVICE_TIERS:
            msg = f"Invalid service_tier {service_tier!r}; expected one of {sorted(VALID_SERVICE_TIERS)}"
            raise ValueError(msg)
        self.model = model
        self.api_key = api_key
        self.vertexai = vertexai
        self.project = project
        self.location = location
        self.thinking_budget = thinking_budget
        self.thinking_level = thinking_level
        self.include_thoughts = include_thoughts
        self.temperature = temperature
        self.service_tier: ServiceTier | None = service_tier
        self.response_schema = response_schema
        self.cached_content = cached_content
        self.http_client = http_client
        self.http_options = http_options
        self._client = client
        self._owns_client = client is None
        self._owned_http_client: httpx2.AsyncClient | None = None
        self._types_module: Any | None = None

    async def __aenter__(self) -> "Self":
        """Enter the asynchronous context manager."""
        return self

    async def __aexit__(self, *args: "object") -> "None":
        """Close internally owned SDK and HTTP clients on context exit."""
        await self.aclose()

    async def aclose(self) -> "None":
        """Close internally owned Google GenAI SDK and `httpx2.AsyncClient` resources."""
        if self._client is not None and self._owns_client:
            client, self._client = self._client, None
            aio = getattr(client, "aio", None)
            aclose_fn = getattr(aio, "aclose", None) if aio is not None else None
            if callable(aclose_fn):
                res = aclose_fn()
                if inspect.isawaitable(res):
                    await res
        if self._owned_http_client is not None:
            http_client, self._owned_http_client = self._owned_http_client, None
            await http_client.aclose()

    @property
    def provider_name(self) -> "str":
        """Return canonical OpenTelemetry provider name."""
        return "gcp.vertex_ai" if self.vertexai else "gcp.gemini"

    @property
    def capabilities(self) -> "ModelCapabilities":
        """Return model capabilities advertised by `GoogleGenAIClient`."""
        return ModelCapabilities(
            structured_output=True,
            prompt_caching=True,
            multimodal=True,
            thinking=True,
            service_tiers=("flex", "standard", "priority", "deferred"),
        )

    def _build_http_options(self, types_module: "Any") -> "Any | None":
        """Build google.genai.types.HttpOptions wired with httpx2.AsyncClient when configured."""
        if self.http_options is not None:
            return self.http_options
        http_options_cls = getattr(types_module, "HttpOptions", None)
        if http_options_cls is None:
            return None
        if self.http_client is not None:
            return http_options_cls(httpx_async_client=self.http_client)
        if self._owned_http_client is None:
            self._owned_http_client = httpx2.AsyncClient(follow_redirects=False)
        return http_options_cls(httpx_async_client=self._owned_http_client)

    def _ensure_client(self) -> "tuple[Any, Any]":
        """Lazily load google.genai and cache the types module and SDK client."""
        if self._client is not None and self._types_module is not None:
            return self._client, self._types_module

        try:
            types_module = self._types_module if self._types_module is not None else import_module("google.genai.types")
            if self._client is not None:
                self._types_module = types_module
                return self._client, types_module
            genai_module = import_module("google.genai")
        except ImportError as exc:
            raise MissingDependencyError(
                package="google-genai",
                extra="google-genai",
            ) from exc

        self._types_module = types_module
        client_kwargs: dict[str, Any] = {}
        if self.api_key is not None:
            client_kwargs["api_key"] = self.api_key
        if self.vertexai is not None:
            client_kwargs["vertexai"] = self.vertexai
        if self.project is not None:
            client_kwargs["project"] = self.project
        if self.location is not None:
            client_kwargs["location"] = self.location
        resolved_http_options = self._build_http_options(types_module)
        if resolved_http_options is not None:
            client_kwargs["http_options"] = resolved_http_options

        self._client = genai_module.Client(**client_kwargs)
        return self._client, types_module

    def _resolve_turn_settings(
        self,
        options: "GenerationOptions | None",
    ) -> "tuple[ServiceTier | None, bool, float | None, int | None, Any | None, str | None, int | None, str | None, bool | None]":
        """Merge per-turn `GenerationOptions` over instance defaults."""
        service_tier = (
            options.service_tier if options is not None and options.service_tier is not None else self.service_tier
        )
        stream = options.stream if options is not None and options.stream is not None else True
        temperature = (
            options.temperature if options is not None and options.temperature is not None else self.temperature
        )
        max_tokens = options.max_tokens if options is not None else None
        response_schema = (
            options.response_schema
            if options is not None and options.response_schema is not None
            else self.response_schema
        )
        cached_content = (
            options.cache_key
            if options is not None and options.cache_key is not None
            else (None if options is not None and options.prompt_caching is False else self.cached_content)
        )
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
        return (
            service_tier,
            stream,
            temperature,
            max_tokens,
            response_schema,
            cached_content,
            thinking_budget,
            thinking_level,
            include_thoughts,
        )

    async def _run_deferred_interaction(
        self,
        *,
        client: "Any",
        types: "Any",
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        temperature: "float | None",
        max_tokens: "int | None",
        response_schema: "Any | None",
        cached_content: "str | None",
        thinking_level: "str | None",
        include_thoughts: "bool | None",
    ) -> "list[ModelDelta]":
        """Execute a non-streaming deferred turn using `client.aio.interactions.create`."""
        aio = getattr(client, "aio", None)
        interactions = getattr(aio, "interactions", None) if aio is not None else None
        create_fn: Any = getattr(interactions, "create", None) if interactions is not None else None
        if create_fn is None:
            msg = "Google GenAI client does not support aio.interactions.create required for service_tier='deferred'"
            raise ValueError(msg)

        system_texts, interaction_input = _build_interaction_input(messages)
        instruction_parts = [s for s in [system_instruction, *system_texts] if s]
        kwargs: dict[str, Any] = {
            "model": self.model,
            "service_tier": "deferred",
            "stream": False,
        }
        if interaction_input:
            kwargs["input"] = interaction_input
        if instruction_parts:
            kwargs["system_instruction"] = "\n\n".join(instruction_parts)
        if cached_content is not None:
            kwargs["cached_content"] = cached_content
        if tools:
            interaction_tools: list[dict[str, Any]] = []
            for t in tools:
                entry: dict[str, Any] = {
                    "type": "function",
                    "name": t.name,
                    "description": t.description or "",
                }
                params = t.parameters
                if isinstance(params, dict) and params.get("properties"):
                    entry["parameters"] = params
                interaction_tools.append(entry)
            kwargs["tools"] = interaction_tools

        generation_config: dict[str, Any] = {}
        if temperature is not None:
            generation_config["temperature"] = temperature
        if max_tokens is not None:
            generation_config["max_output_tokens"] = max_tokens
        if thinking_level is not None:
            generation_config["thinking_level"] = thinking_level.lower()
        if include_thoughts is not None:
            generation_config["thinking_summaries"] = "auto" if include_thoughts else "none"
        if generation_config:
            kwargs["generation_config"] = generation_config

        if response_schema is not None:
            resolved_schema, is_genai_schema = _resolve_response_schema(response_schema, types)
            if is_genai_schema and callable(getattr(resolved_schema, "model_dump", None)):
                resolved_schema = resolved_schema.model_dump(exclude_none=True)
            if isinstance(resolved_schema, Mapping):
                kwargs["response_format"] = {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": dict(resolved_schema),
                }

        interaction_result = create_fn(**kwargs)
        interaction = await interaction_result if inspect.isawaitable(interaction_result) else interaction_result
        return _parse_interaction_deltas(interaction, self.model)

    def _build_generate_content_config(
        self,
        *,
        types: "Any",
        folded_instruction: "str | None",
        genai_tools: "list[Any] | None",
        temperature: "float | None",
        max_tokens: "int | None",
        service_tier: "ServiceTier | None",
        response_schema: "Any | None",
        cached_content: "str | None",
        thinking_budget: "int | None",
        thinking_level: "str | None",
        include_thoughts: "bool | None",
    ) -> "Any":
        """Build a `GenerateContentConfig` instance respecting supported fields on `types`."""
        config_cls = types.GenerateContentConfig
        config_kwargs: dict[str, Any] = {}
        if folded_instruction:
            config_kwargs["system_instruction"] = folded_instruction
        if genai_tools:
            config_kwargs["tools"] = genai_tools
        if temperature is not None:
            config_kwargs["temperature"] = temperature
        if max_tokens is not None:
            config_kwargs["max_output_tokens"] = max_tokens

        _apply_service_tier_config(config_kwargs, config_cls, types, service_tier)
        _apply_response_schema_config(config_kwargs, config_cls, types, response_schema)

        if cached_content is not None and _config_supports_field(config_cls, "cached_content"):
            config_kwargs["cached_content"] = cached_content

        thinking_kwargs: dict[str, Any] = {}
        if thinking_budget is not None:
            thinking_kwargs["thinking_budget"] = thinking_budget
        if thinking_level is not None:
            thinking_kwargs["thinking_level"] = thinking_level
        if include_thoughts is not None:
            thinking_kwargs["include_thoughts"] = include_thoughts
        if thinking_kwargs and hasattr(types, "ThinkingConfig"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)

        return config_cls(**config_kwargs)

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """Stream an agent turn using Google GenAI SDK."""
        (
            service_tier,
            stream,
            temperature,
            max_tokens,
            response_schema,
            cached_content,
            thinking_budget,
            thinking_level,
            include_thoughts,
        ) = self._resolve_turn_settings(options)

        if service_tier == "deferred" and stream:
            msg = "service_tier='deferred' cannot be used with streaming; set GenerationOptions(service_tier='deferred', stream=False)"
            raise ValueError(msg)

        client, types = self._ensure_client()

        if service_tier == "deferred":
            for delta in await self._run_deferred_interaction(
                client=client,
                types=types,
                system_instruction=system_instruction,
                messages=messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                response_schema=response_schema,
                cached_content=cached_content,
                thinking_level=thinking_level,
                include_thoughts=include_thoughts,
            ):
                yield delta
            return

        system_texts, contents = _build_contents(messages, types)
        function_declarations = _build_function_declarations(tools, types)
        genai_tools = [types.Tool(function_declarations=function_declarations)] if function_declarations else None

        instruction_parts = [s for s in [system_instruction, *system_texts] if s]
        folded_instruction = "\n\n".join(instruction_parts) if instruction_parts else None
        config = self._build_generate_content_config(
            types=types,
            folded_instruction=folded_instruction,
            genai_tools=genai_tools,
            temperature=temperature,
            max_tokens=max_tokens,
            service_tier=service_tier,
            response_schema=response_schema,
            cached_content=cached_content,
            thinking_budget=thinking_budget,
            thinking_level=thinking_level,
            include_thoughts=include_thoughts,
        )

        last_usage: Any = None
        last_finish_reason: str | None = None
        last_response_model: str | None = None

        if not stream:
            response = await client.aio.models.generate_content(
                model=self.model,
                contents=contents,
                config=config,
            )
            deltas, last_usage, last_finish_reason, last_response_model = _parse_chunk_deltas(response)
            for delta in deltas:
                yield delta
        else:
            response_stream = await client.aio.models.generate_content_stream(
                model=self.model,
                contents=contents,
                config=config,
            )
            try:
                async for chunk in response_stream:
                    deltas, usage, finish_reason, response_model = _parse_chunk_deltas(chunk)
                    if usage is not None:
                        last_usage = usage
                    if finish_reason is not None:
                        last_finish_reason = finish_reason
                    if response_model is not None:
                        last_response_model = response_model
                    for delta in deltas:
                        yield delta
            finally:
                aclose_fn = getattr(response_stream, "aclose", None)
                if callable(aclose_fn):
                    res = aclose_fn()
                    if inspect.isawaitable(res):
                        await res

        if last_usage is not None or last_finish_reason is not None or last_response_model is not None:
            yield ModelDelta(
                event_type="usage",
                prompt_tokens=getattr(last_usage, "prompt_token_count", None) if last_usage is not None else None,
                completion_tokens=(
                    getattr(last_usage, "candidates_token_count", None) if last_usage is not None else None
                ),
                thought_tokens=getattr(last_usage, "thoughts_token_count", None) if last_usage is not None else None,
                cached_input_tokens=(
                    getattr(last_usage, "cached_content_token_count", None) if last_usage is not None else None
                ),
                finish_reason=last_finish_reason,
                response_model=last_response_model or self.model,
            )


class FallbackModelProvider:
    """Resilient `ModelClient` wrapper that fails over across ordered candidates before first delta."""

    def __init__(
        self,
        models: "Sequence[ModelClient]",
        *,
        retryable_statuses: "frozenset[int] | None" = None,
        on_failover: "Callable[[ModelClient, ModelClient, Exception], Any] | None" = None,
    ) -> "None":
        """Initialize failover provider with ordered candidate clients and retry statuses."""
        candidate_tuple = tuple(models)
        if not candidate_tuple:
            msg = "FallbackModelProvider requires at least one ModelClient"
            raise ValueError(msg)

        statuses = DEFAULT_FAILOVER_STATUSES if retryable_statuses is None else frozenset(retryable_statuses)
        if _HTTP_REQUEST_TIMEOUT in statuses:
            msg = "HTTP 408 Request Timeout must not be included in retryable_statuses"
            raise ValueError(msg)

        self._models: tuple[ModelClient, ...] = candidate_tuple
        self._retryable_statuses: frozenset[int] = statuses
        self._on_failover: Callable[[ModelClient, ModelClient, Exception], Any] | None = on_failover

    @property
    def models(self) -> "tuple[ModelClient, ...]":
        """Return immutable tuple of candidate model clients."""
        return self._models

    @property
    def capabilities(self) -> "ModelCapabilities":
        """Return the conservative capability intersection across all wrapped clients."""
        caps_list: list[ModelCapabilities] = []
        for client in self._models:
            raw_caps = getattr(client, "capabilities", None)
            caps_list.append(raw_caps if isinstance(raw_caps, ModelCapabilities) else ModelCapabilities())

        first_tiers = caps_list[0].service_tiers
        seen_tiers: dict[ServiceTier, None] = {}
        for tier in first_tiers:
            if all(tier in caps.service_tiers for caps in caps_list[1:]):
                seen_tiers[tier] = None
        common_tiers = tuple(seen_tiers)
        limits = [caps.max_context_tokens for caps in caps_list]
        resolved_limits = [limit for limit in limits if limit is not None]
        max_context_tokens = min(resolved_limits) if len(resolved_limits) == len(limits) else None

        return ModelCapabilities(
            structured_output=all(caps.structured_output for caps in caps_list),
            prompt_caching=all(caps.prompt_caching for caps in caps_list),
            thinking=all(caps.thinking for caps in caps_list),
            multimodal=all(caps.multimodal for caps in caps_list),
            tool_calling=all(caps.tool_calling for caps in caps_list),
            streaming=all(caps.streaming for caps in caps_list),
            service_tiers=common_tiers,
            max_context_tokens=max_context_tokens,
        )

    @property
    def provider_name(self) -> "str":
        """Return the primary client's provider name or its class name fallback."""
        provider = getattr(self._models[0], "provider_name", None)
        return provider if isinstance(provider, str) else type(self._models[0]).__name__

    def _is_retryable_error(self, exc: "Exception") -> "bool":
        """Return True when `exc` qualifies for pre-delta failover."""
        from litestar_mcp.agent.providers._http import ProviderHTTPError

        if isinstance(exc, ProviderHTTPError):
            return exc.status_code in self._retryable_statuses
        return isinstance(exc, (httpx2.TransportError, TimeoutError, ConnectionError))

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
        options: "GenerationOptions | None" = None,
    ) -> "AsyncIterator[ModelDelta]":
        """Stream a turn, failing over to subsequent clients strictly before the first delta."""
        from litestar_mcp.agent.providers._http import ProviderHTTPError

        for idx, client in enumerate(self._models):
            yielded_any = False
            stream: AsyncIterator[ModelDelta] | None = None
            failover_exc: Exception | None = None
            try:
                stream = stream_turn_with_options(
                    client,
                    system_instruction=system_instruction,
                    messages=messages,
                    tools=tools,
                    options=options,
                )
                async for delta in stream:
                    yielded_any = True
                    yield delta
            except (ProviderHTTPError, httpx2.TransportError, TimeoutError, ConnectionError) as exc:
                if yielded_any or idx + 1 >= len(self._models) or not self._is_retryable_error(exc):
                    raise
                failover_exc = exc
            else:
                return
            finally:
                if stream is not None:
                    aclose_fn = getattr(stream, "aclose", None)
                    if callable(aclose_fn):
                        close_res = aclose_fn()
                        if inspect.isawaitable(close_res):
                            await close_res

            if failover_exc is not None and self._on_failover is not None:
                res = self._on_failover(client, self._models[idx + 1], failover_exc)
                if inspect.isawaitable(res):
                    await res

    async def aclose(self) -> "None":
        """Close all wrapped model clients that define an `aclose` method."""
        for client in self._models:
            aclose_fn = getattr(client, "aclose", None)
            if callable(aclose_fn):
                res = aclose_fn()
                if inspect.isawaitable(res):
                    await res

"""Native msgspec A2UI v1.0 wire models, configuration, and MCP protocol helpers."""

import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.content import MCPToolResult

__all__ = (
    "A2UI_BASIC_CATALOG_ID",
    "A2UI_EXTENSION",
    "A2UI_MCP_CATALOG_ID",
    "A2UI_MIME_TYPE",
    "A2UI_PROTOCOL_VERSION",
    "A2UI_RENDERER_DATA_MODEL_META_KEY",
    "A2UI_RESERVED_TOOLS",
    "A2UI_URI_SCHEME",
    "A2UIAgentFunctionResponse",
    "A2UICallRendererFunction",
    "A2UIConfig",
    "A2UICreateSurface",
    "A2UIDeleteSurface",
    "A2UIMessage",
    "A2UIReservedToolHandler",
    "A2UIUpdateComponents",
    "A2UIUpdateDataModel",
    "a2ui_reserved_tool_meta",
    "a2ui_reserved_tool_schemas",
    "a2ui_tool_meta",
    "a2ui_tool_result",
    "decode_a2ui_messages",
    "encode_a2ui_messages",
    "extract_a2ui_renderer_capabilities",
    "extract_a2ui_renderer_data_model",
    "normalize_a2ui_config",
    "validate_a2ui_message",
)

A2UI_PROTOCOL_VERSION: str = "1.0"
"""Supported A2UI wire protocol version string."""

A2UI_EXTENSION: str = "org.a2ui/ui"
"""MCP extension capability identifier for A2UI v1.0."""

A2UI_MIME_TYPE: str = "application/a2ui+json"
"""Canonical MIME type for A2UI v1.0 JSON message arrays."""

A2UI_URI_SCHEME: str = "a2ui://"
"""URI scheme identifying declarative A2UI surface layout resources."""

A2UI_RENDERER_DATA_MODEL_META_KEY: str = "org.a2ui/rendererDataModel"
"""MCP request `_meta` key carrying the synchronized A2UI renderer data model."""

A2UI_BASIC_CATALOG_ID: str = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
"""Default A2UI v1.0 basic component catalog URI."""

A2UI_MCP_CATALOG_ID: str = "https://a2ui.org/specification/v1_0/catalogs/mcp/catalog.json"
"""A2UI v1.0 MCP catalog URI."""

A2UI_RESERVED_TOOLS: tuple[str, ...] = (
    "a2ui_action",
    "a2ui_error",
    "a2ui_call_function",
    "a2ui_function_response",
)
"""Reserved app-only tool names defined by the A2UI v1.0 MCP extension."""

_A2UI_CLIENT_CAPABILITIES_META_KEY: str = "io.modelcontextprotocol/clientCapabilities"
_A2UI_VALID_VISIBILITY: frozenset[str] = frozenset({"model", "app"})
_JSON_SCHEMA_2020_12: str = "https://json-schema.org/draft/2020-12/schema"

A2UIReservedToolHandler = Callable[[dict[str, Any], Any], Awaitable[Any] | Any]
"""Callback signature for reserved `a2ui_*` app-only tool handlers."""


class A2UICreateSurface(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `createSurface` operation payload."""

    surface_id: str
    """Unique identifier for the surface to create."""
    catalog_id: str = A2UI_BASIC_CATALOG_ID
    """Component catalog URI used by the surface."""
    components: list[dict[str, Any]] | msgspec.UnsetType = msgspec.UNSET
    """Optional initial component list emitted with surface creation."""
    data_model: dict[str, Any] | msgspec.UnsetType = msgspec.UNSET
    """Optional initial surface data model dictionary."""
    send_data_model: bool = False
    """Whether the renderer should synchronize the surface data model back on requests."""


class A2UIUpdateComponents(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `updateComponents` operation payload."""

    surface_id: str
    """Target surface identifier."""
    components: list[dict[str, Any]]
    """Ordered component definitions updating the target surface."""


class A2UIUpdateDataModel(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `updateDataModel` operation payload."""

    surface_id: str
    """Target surface identifier."""
    path: str = "/"
    """RFC 6901 JSON Pointer path within the surface data model."""
    value: Any = msgspec.UNSET
    """Replacement value at `path`, preserving explicit JSON `null` when set to `None`."""


class A2UIDeleteSurface(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `deleteSurface` operation payload."""

    surface_id: str
    """Identifier of the surface to remove."""


class A2UICallRendererFunction(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `callRendererFunction` operation payload."""

    surface_id: str
    """Target surface identifier hosting the renderer function."""
    function_call_id: str
    """Correlation identifier for the renderer function invocation."""
    name: str
    """Name of the renderer function to invoke."""
    arguments: dict[str, Any] = msgspec.field(default_factory=dict)
    """Arguments dictionary passed to the renderer function."""


class A2UIAgentFunctionResponse(msgspec.Struct, kw_only=True, rename="camel"):
    """A2UI v1.0 `agentFunctionResponse` operation payload."""

    function_call_id: str
    """Correlation identifier matching the originating renderer function call."""
    surface_id: str | msgspec.UnsetType = msgspec.UNSET
    """Optional target surface identifier associated with the function response."""
    value: Any = msgspec.UNSET
    """Return value when the call succeeded, preserving explicit JSON `null` when `None`."""
    error: dict[str, Any] | msgspec.UnsetType = msgspec.UNSET
    """Error payload when the call failed; mutually exclusive with `value`."""

    def __post_init__(self) -> None:
        if self.value is not msgspec.UNSET and self.error is not msgspec.UNSET:
            msg = "A2UIAgentFunctionResponse cannot set both 'value' and 'error'"
            raise ValueError(msg)


class A2UIMessage(msgspec.Struct, kw_only=True, rename="camel"):
    """Single-operation A2UI v1.0 message envelope."""

    version: str = A2UI_PROTOCOL_VERSION
    """A2UI wire protocol version string."""
    create_surface: A2UICreateSurface | msgspec.UnsetType = msgspec.UNSET
    """Optional `createSurface` operation."""
    update_components: A2UIUpdateComponents | msgspec.UnsetType = msgspec.UNSET
    """Optional `updateComponents` operation."""
    update_data_model: A2UIUpdateDataModel | msgspec.UnsetType = msgspec.UNSET
    """Optional `updateDataModel` operation."""
    delete_surface: A2UIDeleteSurface | msgspec.UnsetType = msgspec.UNSET
    """Optional `deleteSurface` operation."""
    call_renderer_function: A2UICallRendererFunction | msgspec.UnsetType = msgspec.UNSET
    """Optional `callRendererFunction` operation."""
    agent_function_response: A2UIAgentFunctionResponse | msgspec.UnsetType = msgspec.UNSET
    """Optional `agentFunctionResponse` operation."""

    def __post_init__(self) -> None:
        validate_a2ui_message(self)


def _normalize_non_empty_str_tuple(value: object, *, field_name: str) -> tuple[str, ...]:
    is_valid_seq = isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    if not is_valid_seq:
        msg = f"{field_name} must be a sequence of non-empty strings, not {type(value).__name__}"
        raise ValueError(msg)
    normalized: list[str] = []
    for item in cast("Sequence[object]", value):
        if not isinstance(item, str) or not item.strip():
            msg = f"{field_name} entries must be non-empty strings, got {item!r}"
            raise ValueError(msg)
        normalized.append(item)
    return tuple(normalized)


@dataclass(slots=True)
class A2UIConfig:
    """Configuration for the A2UI v1.0 MCP extension."""

    enabled: "bool | None" = None
    """Enable (`True`), disable (`False`), or auto-detect (`None`) A2UI capability advertisement."""
    supported_catalog_ids: "Sequence[str]" = (A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID)
    """Ordered catalog URIs advertised in `agentCapabilities.supportedCatalogIds`."""
    accepts_inline_catalogs: "bool" = False
    """Whether the server accepts client-supplied inline component catalogs."""
    supported_versions: "Sequence[str]" = (A2UI_PROTOCOL_VERSION,)
    """Supported A2UI wire versions advertised in `agentCapabilities.supportedVersions`."""
    action_handler: "A2UIReservedToolHandler | None" = None
    """Optional handler registered for the reserved app-only `a2ui_action` tool."""
    error_handler: "A2UIReservedToolHandler | None" = None
    """Optional handler registered for the reserved app-only `a2ui_error` tool."""
    call_function_handler: "A2UIReservedToolHandler | None" = None
    """Optional handler registered for the reserved app-only `a2ui_call_function` tool."""
    function_response_handler: "A2UIReservedToolHandler | None" = None
    """Optional handler registered for the reserved app-only `a2ui_function_response` tool."""

    def __post_init__(self) -> "None":
        self.supported_catalog_ids = _normalize_non_empty_str_tuple(
            self.supported_catalog_ids,
            field_name="supported_catalog_ids",
        )
        self.supported_versions = _normalize_non_empty_str_tuple(
            self.supported_versions,
            field_name="supported_versions",
        )


def normalize_a2ui_config(value: "bool | A2UIConfig | None") -> "A2UIConfig | None":
    """Normalize a boolean or explicit `A2UIConfig` value into `A2UIConfig | None`.

    Args:
        value: Raw configuration value (`None`, `bool`, or `A2UIConfig`).

    Returns:
        Normalized `A2UIConfig` instance or `None`.

    Raises:
        TypeError: When `value` is not `None`, `bool`, or `A2UIConfig`.
    """
    raw: object = value
    if raw is None:
        return None
    if isinstance(raw, bool):
        return A2UIConfig(enabled=raw)
    if isinstance(raw, A2UIConfig):
        return raw
    msg = f"Expected bool, A2UIConfig, or None for a2ui config, got {type(raw).__name__}"
    raise TypeError(msg)


def _validate_surface_id(value: object, *, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        msg = f"{label}.surface_id must be a non-empty string"
        raise ValueError(msg)


def _validate_non_empty_str(value: object, *, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        msg = f"{label} must be a non-empty string"
        raise ValueError(msg)


def validate_a2ui_message(message: "A2UIMessage") -> "A2UIMessage":
    """Validate an `A2UIMessage` envelope and its active A2UI v1.0 operation.

    Args:
        message: Candidate `A2UIMessage` envelope.

    Returns:
        The validated `A2UIMessage` instance.

    Raises:
        ValueError: If the version, operation count, surface ID, JSON Pointer path,
            or function response payload violates A2UI v1.0 rules.
    """
    raw_message: object = message
    if not isinstance(raw_message, A2UIMessage):
        msg = f"Expected A2UIMessage instance, got {type(raw_message).__name__}"
        raise TypeError(msg)
    if message.version != A2UI_PROTOCOL_VERSION:
        msg = f"Unsupported A2UI protocol version {message.version!r}; expected {A2UI_PROTOCOL_VERSION!r}"
        raise ValueError(msg)

    operations = (
        message.create_surface,
        message.update_components,
        message.update_data_model,
        message.delete_surface,
        message.call_renderer_function,
        message.agent_function_response,
    )
    if any(op is None for op in operations):
        msg = "A2UIMessage operation fields must not be None"
        raise ValueError(msg)
    active = [op for op in operations if op is not msgspec.UNSET and op is not None]
    if len(active) != 1:
        msg = f"A2UIMessage must specify exactly one operation, got {len(active)}"
        raise ValueError(msg)

    op = active[0]
    if isinstance(op, A2UIAgentFunctionResponse):
        _validate_non_empty_str(op.function_call_id, label="A2UIAgentFunctionResponse.function_call_id")
        if op.surface_id is not msgspec.UNSET:
            _validate_surface_id(op.surface_id, label="A2UIAgentFunctionResponse")
        if op.value is not msgspec.UNSET and op.error is not msgspec.UNSET:
            msg = "A2UIAgentFunctionResponse cannot set both 'value' and 'error'"
            raise ValueError(msg)
        return message

    _validate_surface_id(op.surface_id, label=type(op).__name__)
    if isinstance(op, A2UICreateSurface):
        _validate_non_empty_str(op.catalog_id, label="A2UICreateSurface.catalog_id")
    if isinstance(op, A2UIUpdateDataModel) and (not isinstance(op.path, str) or not op.path.startswith("/")):
        msg = f"A2UIUpdateDataModel.path must be a JSON Pointer starting with '/', got {op.path!r}"
        raise ValueError(msg)
    if isinstance(op, A2UICallRendererFunction):
        _validate_non_empty_str(op.function_call_id, label="A2UICallRendererFunction.function_call_id")
        _validate_non_empty_str(op.name, label="A2UICallRendererFunction.name")
    return message


def _convert_mapping_to_message(item: "Mapping[str, Any]") -> "A2UIMessage":
    if "version" not in item:
        msg = "A2UI message object must include an explicit 'version' key"
        raise ValueError(msg)
    try:
        converted = msgspec.convert(dict(item), A2UIMessage)
    except msgspec.ValidationError as exc:
        msg = f"Invalid A2UI message object: {exc}"
        raise ValueError(msg) from exc
    return validate_a2ui_message(converted)


def encode_a2ui_messages(messages: "Sequence[A2UIMessage | Mapping[str, Any]]") -> "bytes":
    """Validate and encode a sequence of A2UI v1.0 messages into UTF-8 JSON array bytes.

    Args:
        messages: Sequence of `A2UIMessage` instances or raw A2UI message mappings.

    Returns:
        UTF-8 JSON array bytes.

    Raises:
        ValueError: When `messages` is invalid or any message fails validation.
    """
    is_non_container = isinstance(messages, (str, bytes, bytearray, memoryview, Mapping))
    if is_non_container:
        msg = "messages must be a sequence of A2UIMessage or mapping objects"
        raise ValueError(msg)
    validated: list[A2UIMessage] = []
    for item in messages:
        is_message = isinstance(item, A2UIMessage)
        is_mapping = isinstance(item, Mapping)
        if is_message:
            validated.append(validate_a2ui_message(cast("A2UIMessage", item)))
        elif is_mapping:
            validated.append(_convert_mapping_to_message(cast("Mapping[str, Any]", item)))
        else:
            msg = f"Expected A2UIMessage or mapping, got {type(item).__name__}"
            raise ValueError(msg)
    return encode_json(validated)


def decode_a2ui_messages(payload: "bytes | str | Sequence[Mapping[str, Any]]") -> "list[A2UIMessage]":
    """Decode and validate an A2UI v1.0 JSON array payload or sequence of mappings.

    Args:
        payload: JSON array bytes/string or sequence of raw message mappings.

    Returns:
        List of validated `A2UIMessage` envelopes.

    Raises:
        ValueError: When JSON decoding fails, the top-level value is not an array,
            any item is missing `"version"`, or validation fails.
    """
    if isinstance(payload, (bytes, bytearray, memoryview, str)):
        raw_payload: bytes | str = bytes(payload) if isinstance(payload, (bytearray, memoryview)) else payload
        try:
            parsed = decode_json(raw_payload)
        except (msgspec.DecodeError, SerializationException) as exc:
            msg = f"Invalid A2UI JSON payload: {exc}"
            raise ValueError(msg) from exc
        is_array = isinstance(parsed, list)
        if not is_array:
            msg = f"A2UI payload must be a JSON array, got {type(parsed).__name__}"
            raise ValueError(msg)
        items: Sequence[Any] = parsed
    else:
        is_seq = isinstance(payload, Sequence) and not isinstance(payload, Mapping)
        if not is_seq:
            msg = f"A2UI payload must be a JSON array or sequence of mappings, got {type(payload).__name__}"
            raise ValueError(msg)
        items = payload

    messages: list[A2UIMessage] = []
    for item in items:
        is_mapping = isinstance(item, Mapping)
        if not is_mapping:
            msg = f"Each A2UI message entry must be an object, got {type(item).__name__}"
            raise ValueError(msg)
        messages.append(_convert_mapping_to_message(item))
    return messages


def _normalize_visibility(
    value: "Sequence[Literal['model', 'app']] | None",
    *,
    field_name: str,
) -> "list[str] | None":
    if value is None:
        return None
    is_valid_seq = isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    if not is_valid_seq:
        msg = f"{field_name} must be a non-empty sequence containing 'model' and/or 'app'"
        raise ValueError(msg)
    items = list(value)
    if not items:
        msg = f"{field_name} must not be empty"
        raise ValueError(msg)
    normalized: list[str] = []
    for entry in items:
        if entry not in _A2UI_VALID_VISIBILITY:
            msg = f"{field_name} entries must be 'model' or 'app', got {entry!r}"
            raise ValueError(msg)
        normalized.append(entry)
    return normalized


def a2ui_tool_meta(
    *,
    resource_uri: "str | None" = None,
    mime_type: "str" = A2UI_MIME_TYPE,
    visibility: "Sequence[Literal['model', 'app']] | None" = None,
    structured_content_surface_id: "str | None" = None,
    mcp_app_resource_uri: "str | None" = None,
    mcp_app_visibility: "Sequence[Literal['model', 'app']] | None" = None,
) -> "dict[str, Any]":
    """Build `_meta` tool metadata linking A2UI v1.0 and optional SEP-1865 MCP Apps UIs.

    Args:
        resource_uri: Optional `a2ui://` layout resource URI linked to the tool.
        mime_type: MIME type emitted alongside `resource_uri`.
        visibility: Optional A2UI visibility list (`"model"`, `"app"`).
        structured_content_surface_id: Optional surface ID bound to root `structuredContent`.
        mcp_app_resource_uri: Optional SEP-1865 `ui://` HTML fallback resource URI.
        mcp_app_visibility: Optional SEP-1865 visibility list (`"model"`, `"app"`).

    Returns:
        Tool descriptor `_meta` dictionary containing `"org.a2ui/ui"` and, when
        requested, `"ui"`.

    Raises:
        ValueError: When URIs use invalid schemes or visibility contains invalid values.
    """
    a2ui_section: dict[str, Any] = {}
    if resource_uri is not None:
        if not isinstance(resource_uri, str) or not resource_uri.startswith(A2UI_URI_SCHEME):
            msg = f"resource_uri must start with {A2UI_URI_SCHEME!r}, got {resource_uri!r}"
            raise ValueError(msg)
        _validate_non_empty_str(mime_type, label="mime_type")
        a2ui_section["resourceUri"] = resource_uri
        a2ui_section["mimeType"] = mime_type

    normalized_visibility = _normalize_visibility(visibility, field_name="visibility")
    if normalized_visibility is not None:
        a2ui_section["visibility"] = normalized_visibility

    if structured_content_surface_id is not None:
        _validate_non_empty_str(structured_content_surface_id, label="structured_content_surface_id")
        a2ui_section["structuredContentSurfaceId"] = structured_content_surface_id

    meta: dict[str, Any] = {A2UI_EXTENSION: a2ui_section}

    normalized_mcp_app_visibility = _normalize_visibility(mcp_app_visibility, field_name="mcp_app_visibility")
    if mcp_app_resource_uri is not None and (
        not isinstance(mcp_app_resource_uri, str) or not mcp_app_resource_uri.startswith("ui://")
    ):
        msg = f"mcp_app_resource_uri must start with 'ui://', got {mcp_app_resource_uri!r}"
        raise ValueError(msg)

    if mcp_app_resource_uri is not None or normalized_mcp_app_visibility is not None:
        ui_section: dict[str, Any] = {}
        if mcp_app_resource_uri is not None:
            ui_section["resourceUri"] = mcp_app_resource_uri
        if normalized_mcp_app_visibility is not None:
            ui_section["visibility"] = normalized_mcp_app_visibility
        meta["ui"] = ui_section

    return meta


def a2ui_reserved_tool_meta() -> "dict[str, Any]":
    """Return dual-namespace `visibility: ["app"]` metadata for reserved `a2ui_*` tools.

    Returns:
        Dictionary enforcing app-only visibility under `"org.a2ui/ui"` and `"ui"`.
    """
    return {
        A2UI_EXTENSION: {"visibility": ["app"]},
        "ui": {"visibility": ["app"]},
    }


_RESERVED_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "a2ui_action": {
        "$schema": _JSON_SCHEMA_2020_12,
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Action identifier emitted by the A2UI surface."},
            "surfaceId": {"type": "string", "description": "Identifier of the originating A2UI surface."},
            "sourceComponentId": {
                "type": "string",
                "description": "Optional identifier of the component that triggered the action.",
            },
            "timestamp": {
                "type": "string",
                "description": "Optional ISO-8601 timestamp when the action was triggered.",
            },
            "context": {
                "type": "object",
                "description": "Optional key-value payload associated with the action.",
            },
        },
        "required": ["name", "surfaceId"],
        "additionalProperties": True,
    },
    "a2ui_error": {
        "$schema": _JSON_SCHEMA_2020_12,
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Machine-readable A2UI error code."},
            "message": {"type": "string", "description": "Human-readable error description."},
            "surfaceId": {
                "type": "string",
                "description": "Optional identifier of the surface where the error occurred.",
            },
            "path": {"type": "string", "description": "Optional JSON Pointer path related to the error."},
            "details": {"type": "object", "description": "Optional structured error context."},
        },
        "required": ["code", "message"],
        "additionalProperties": True,
    },
    "a2ui_call_function": {
        "$schema": _JSON_SCHEMA_2020_12,
        "type": "object",
        "properties": {
            "surfaceId": {"type": "string", "description": "Identifier of the A2UI surface."},
            "functionCallId": {
                "type": "string",
                "description": "Unique identifier correlating the renderer function call.",
            },
            "name": {"type": "string", "description": "Name of the function to invoke."},
            "arguments": {"type": "object", "description": "Arguments passed to the function."},
        },
        "required": ["surfaceId", "functionCallId", "name"],
        "additionalProperties": True,
    },
    "a2ui_function_response": {
        "$schema": _JSON_SCHEMA_2020_12,
        "type": "object",
        "properties": {
            "functionCallId": {
                "type": "string",
                "description": "Correlation identifier matching the renderer function call.",
            },
            "surfaceId": {
                "type": "string",
                "description": "Optional identifier of the A2UI surface.",
            },
            "value": {"description": "Return value from the function call when successful."},
            "error": {"type": "object", "description": "Error object returned when the function call failed."},
        },
        "required": ["functionCallId"],
        "additionalProperties": True,
    },
}


def a2ui_reserved_tool_schemas() -> "dict[str, dict[str, Any]]":
    """Return JSON Schema 2020-12 input schemas keyed by reserved `a2ui_*` tool name.

    Returns:
        Deep-copied mapping of reserved tool names to JSON Schema 2020-12 object schemas.
    """
    return copy.deepcopy(_RESERVED_TOOL_SCHEMAS)


def a2ui_tool_result(
    messages: "Sequence[A2UIMessage | Mapping[str, Any]]" = (),
    *,
    text_fallback: "str",
    structured_content: "dict[str, Any] | None" = None,
    structured_content_surface_id: "str | None" = None,
    embed_resource_uri: "str | None" = None,
    extra_meta: "Mapping[str, Any] | None" = None,
    is_error: "bool" = False,
) -> "MCPToolResult":
    """Build an `MCPToolResult` carrying A2UI v1.0 messages, fallback text, and optional embedded resource.

    Args:
        messages: Sequence of `A2UIMessage` envelopes or raw mappings.
        text_fallback: Plain text fallback block for non-UI callers.
        structured_content: Optional JSON object emitted under `structuredContent`.
        structured_content_surface_id: Optional surface ID bound to root `structuredContent`.
        embed_resource_uri: Optional `a2ui://` URI emitted as an `EmbeddedResource` block.
        extra_meta: Optional extra `_meta` entries merged without mutating caller dicts.
        is_error: Whether the tool result represents an execution error (`isError`).

    Returns:
        Configured `MCPToolResult` ready for MCP serialization.

    Raises:
        ValueError: When `messages` fail validation or `embed_resource_uri` does not
            start with `"a2ui://"`.
    """
    raw_text_fallback: object = text_fallback
    if not isinstance(raw_text_fallback, str):
        msg = f"text_fallback must be a str, got {type(raw_text_fallback).__name__}"
        raise TypeError(msg)

    encoded_bytes = encode_a2ui_messages(messages)
    decoded_messages = cast("list[dict[str, Any]]", decode_json(encoded_bytes))

    content_blocks: list[dict[str, Any]] = [{"type": "text", "text": text_fallback}]
    if embed_resource_uri is not None:
        if not isinstance(embed_resource_uri, str) or not embed_resource_uri.startswith(A2UI_URI_SCHEME):
            msg = f"embed_resource_uri must start with {A2UI_URI_SCHEME!r}, got {embed_resource_uri!r}"
            raise ValueError(msg)
        content_blocks.append(
            {
                "type": "resource",
                "resource": {
                    "uri": embed_resource_uri,
                    "mimeType": A2UI_MIME_TYPE,
                    "text": encoded_bytes.decode("utf-8"),
                },
                "annotations": {"audience": ["user"]},
            }
        )

    a2ui_meta: dict[str, Any] = {"messages": decoded_messages}
    if structured_content_surface_id is not None:
        _validate_non_empty_str(structured_content_surface_id, label="structured_content_surface_id")
        a2ui_meta["structuredContentSurfaceId"] = structured_content_surface_id

    merged_meta: dict[str, Any] = {}
    if extra_meta is not None:
        raw_extra_meta: object = extra_meta
        if not isinstance(raw_extra_meta, Mapping):
            msg = f"extra_meta must be a mapping, got {type(raw_extra_meta).__name__}"
            raise TypeError(msg)
        merged_meta = copy.deepcopy(dict(raw_extra_meta))

    existing_a2ui = merged_meta.get(A2UI_EXTENSION)
    if isinstance(existing_a2ui, Mapping):
        combined_a2ui = copy.deepcopy(dict(existing_a2ui))
        combined_a2ui.update(a2ui_meta)
        merged_meta[A2UI_EXTENSION] = combined_a2ui
    else:
        merged_meta[A2UI_EXTENSION] = a2ui_meta

    if structured_content is None:
        return MCPToolResult(
            content=content_blocks,
            is_error=is_error,
            meta=merged_meta,
        )

    return MCPToolResult(
        content=content_blocks,
        structured_content=copy.deepcopy(dict(structured_content)),
        is_error=is_error,
        meta=merged_meta,
    )


def _extract_extension_a2ui_caps(capabilities: "Any") -> "dict[str, Any] | None":
    if not isinstance(capabilities, Mapping):
        return None
    extensions: Any = capabilities.get("extensions")
    if not isinstance(extensions, Mapping):
        return None
    a2ui_caps: Any = extensions.get(A2UI_EXTENSION)
    if isinstance(a2ui_caps, Mapping):
        return copy.deepcopy(dict(a2ui_caps))
    return None


def extract_a2ui_renderer_capabilities(
    *,
    meta: "Mapping[str, Any] | None" = None,
    client_capabilities: "Mapping[str, Any] | None" = None,
    session_capabilities: "Mapping[str, Any] | None" = None,
) -> "dict[str, Any] | None":
    """Extract A2UI renderer capabilities in strict MCP protocol precedence order.

    Precedence:
        1. `2026-07-28` request `meta["io.modelcontextprotocol/clientCapabilities"].extensions["org.a2ui/ui"]`
           or explicit `client_capabilities["extensions"]["org.a2ui/ui"]`.
        2. Per-call `meta["a2ui"]` (`rendererCapabilities` mapping or direct capability keys,
           ignoring `rendererDataModel`-only objects).
        3. `2025-*` `session_capabilities["extensions"]["org.a2ui/ui"]`.

    Args:
        meta: Request `_meta` mapping.
        client_capabilities: Current-request client capabilities mapping.
        session_capabilities: `2025-*` session-initialized client capabilities mapping.

    Returns:
        Deep-copied capability dictionary or `None` when absent.
    """
    if isinstance(meta, Mapping):
        from_meta_caps = _extract_extension_a2ui_caps(meta.get(_A2UI_CLIENT_CAPABILITIES_META_KEY))
        if from_meta_caps is not None:
            return from_meta_caps

    from_client_caps = _extract_extension_a2ui_caps(client_capabilities)
    if from_client_caps is not None:
        return from_client_caps

    if isinstance(meta, Mapping):
        meta_a2ui: Any = meta.get("a2ui")
        if isinstance(meta_a2ui, Mapping):
            nested_caps: Any = meta_a2ui.get("rendererCapabilities")
            if isinstance(nested_caps, Mapping):
                return copy.deepcopy(dict(nested_caps))
            direct_caps = {
                key: value
                for key, value in meta_a2ui.items()
                if key not in {"rendererDataModel", "rendererCapabilities"}
            }
            if direct_caps:
                return copy.deepcopy(direct_caps)

    return _extract_extension_a2ui_caps(session_capabilities)


def extract_a2ui_renderer_data_model(meta: "Mapping[str, Any] | None") -> "dict[str, Any] | None":
    """Extract synchronized A2UI renderer data model from request `_meta`.

    Reads `meta["org.a2ui/rendererDataModel"]` first, falling back to
    `meta["a2ui"]["rendererDataModel"]`.

    Args:
        meta: Request `_meta` mapping.

    Returns:
        Deep-copied data model dictionary or `None` when absent or non-mapping.
    """
    if not isinstance(meta, Mapping):
        return None
    primary: Any = meta.get(A2UI_RENDERER_DATA_MODEL_META_KEY)
    if isinstance(primary, Mapping):
        return copy.deepcopy(dict(primary))
    meta_a2ui: Any = meta.get("a2ui")
    if isinstance(meta_a2ui, Mapping):
        fallback: Any = meta_a2ui.get("rendererDataModel")
        if isinstance(fallback, Mapping):
            return copy.deepcopy(dict(fallback))
    return None

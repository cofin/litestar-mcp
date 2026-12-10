"""A2UI v1.0 A2A extension primitives, header parsing, metadata extraction, and DataPart codecs."""

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from a2a.extensions.common import HTTP_EXTENSION_HEADER, get_requested_extensions
from a2a.types import AgentCard, AgentExtension, Message, Part
from google.protobuf.json_format import MessageToDict, ParseDict  # type: ignore[import-untyped]

from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_MIME_TYPE,
    A2UIMessage,
    decode_a2ui_messages,
    encode_a2ui_messages,
)

__all__ = (
    "A2UI_A2A_EXTENSION",
    "A2UI_A2A_MIME_TYPE",
    "A2UI_RENDERER_CAPABILITIES_KEY",
    "A2UI_RENDERER_DATA_MODEL_KEY",
    "X_A2A_EXTENSION_HEADER",
    "A2AA2UIConfig",
    "attach_a2ui_extension",
    "build_a2ui_agent_extension",
    "decode_a2ui_data_part",
    "encode_a2ui_data_part",
    "extract_a2a_a2ui_capabilities",
    "extract_a2a_a2ui_data_model",
    "is_a2ui_data_part",
    "normalize_a2a_a2ui_config",
    "parse_a2a_extension_headers",
)

A2UI_A2A_EXTENSION: str = "https://a2ui.org/a2a-extension/a2ui/v1.0"
"""Official A2A 1.0 extension URI for A2UI v1.0 generative UI."""

A2UI_A2A_MIME_TYPE: str = A2UI_MIME_TYPE
"""MIME type attached to A2A DataPart items carrying A2UI v1.0 message lists."""

X_A2A_EXTENSION_HEADER: str = "X-A2A-Extensions"
"""Legacy and A2UI extension HTTP header parsed alongside `A2A-Extensions`."""

A2UI_RENDERER_CAPABILITIES_KEY: str = "a2uiRendererCapabilities"
"""A2A `Message.metadata` key carrying per-turn A2UI renderer capabilities."""

A2UI_RENDERER_DATA_MODEL_KEY: str = "a2uiRendererDataModel"
"""A2A `Message.metadata` key carrying per-turn synchronized A2UI surface data models."""


def _normalize_catalog_ids(value: object) -> tuple[str, ...]:
    is_valid_seq = isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    if not is_valid_seq:
        msg = f"supported_catalog_ids must be a sequence of non-empty strings, not {type(value).__name__}"
        raise ValueError(msg)
    normalized: list[str] = []
    for item in cast("Sequence[object]", value):
        if not isinstance(item, str) or not item.strip():
            msg = f"supported_catalog_ids entries must be non-empty strings, got {item!r}"
            raise ValueError(msg)
        normalized.append(item)
    return tuple(normalized)


def _message_to_dict(message: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", MessageToDict(message))


@dataclass(frozen=True, slots=True)
class A2AA2UIConfig:
    """Configuration for advertising and activating the A2UI v1.0 A2A extension."""

    supported_catalog_ids: "Sequence[str]" = (A2UI_BASIC_CATALOG_ID,)
    """Ordered catalog URIs advertised in `AgentExtension.params.supportedCatalogIds`."""
    accepts_inline_catalogs: "bool" = False
    """Whether the A2A agent accepts inline component catalogs from renderers."""
    required: "bool" = False
    """Whether clients must negotiate the A2UI v1.0 extension before invoking the agent."""
    description: "str" = "A2UI v1.0 declarative generative UI extension."
    """Human-readable description published in `AgentCard.capabilities.extensions`."""

    def __post_init__(self) -> None:
        normalized = _normalize_catalog_ids(self.supported_catalog_ids)
        object.__setattr__(self, "supported_catalog_ids", normalized)
        raw_accepts: object = self.accepts_inline_catalogs
        if not isinstance(raw_accepts, bool):
            msg = f"accepts_inline_catalogs must be a bool, got {type(raw_accepts).__name__}"
            raise TypeError(msg)
        raw_required: object = self.required
        if not isinstance(raw_required, bool):
            msg = f"required must be a bool, got {type(raw_required).__name__}"
            raise TypeError(msg)
        raw_description: object = self.description
        if not isinstance(raw_description, str):
            msg = f"description must be a str, got {type(raw_description).__name__}"
            raise TypeError(msg)


def normalize_a2a_a2ui_config(value: "bool | A2AA2UIConfig | None") -> "A2AA2UIConfig | None":
    """Normalize a boolean or explicit `A2AA2UIConfig` value into `A2AA2UIConfig | None`.

    Args:
        value: Raw configuration value (`None`, `bool`, or `A2AA2UIConfig`).

    Returns:
        Normalized `A2AA2UIConfig` instance when enabled, or `None` when disabled/unset.

    Raises:
        TypeError: When `value` is not `None`, `bool`, or `A2AA2UIConfig`.
    """
    raw: object = value
    if raw is None:
        return None
    if isinstance(raw, bool):
        return A2AA2UIConfig() if raw else None
    if isinstance(raw, A2AA2UIConfig):
        return raw
    msg = f"Expected bool, A2AA2UIConfig, or None for A2A a2ui config, got {type(raw).__name__}"
    raise TypeError(msg)


def build_a2ui_agent_extension(config: "A2AA2UIConfig | None" = None) -> "AgentExtension":
    """Build an A2A 1.0 `AgentExtension` protobuf descriptor for A2UI v1.0.

    Args:
        config: Optional `A2AA2UIConfig` instance. Defaults to `A2AA2UIConfig()` when `None`.

    Returns:
        Configured `a2a.types.AgentExtension` protobuf message.

    Raises:
        TypeError: When `config` is neither `None` nor an `A2AA2UIConfig`.
    """
    raw_config: object = config
    if raw_config is not None and not isinstance(raw_config, A2AA2UIConfig):
        msg = f"Expected A2AA2UIConfig or None, got {type(raw_config).__name__}"
        raise TypeError(msg)
    cfg = config if config is not None else A2AA2UIConfig()
    extension = AgentExtension()
    ParseDict(
        {
            "uri": A2UI_A2A_EXTENSION,
            "description": cfg.description,
            "required": cfg.required,
            "params": {
                "supportedCatalogIds": list(cfg.supported_catalog_ids),
                "acceptsInlineCatalogs": cfg.accepts_inline_catalogs,
            },
        },
        extension,
    )
    return extension


def attach_a2ui_extension(agent_card: "AgentCard", config: "A2AA2UIConfig | None" = None) -> "AgentCard":
    """Return a cloned `AgentCard` advertising the A2UI v1.0 A2A extension.

    Idempotent: if `agent_card.capabilities.extensions` already declares an entry
    with `uri == A2UI_A2A_EXTENSION`, the cloned card is returned without
    appending a duplicate extension.

    Args:
        agent_card: Source `a2a.types.AgentCard` protobuf message.
        config: Optional `A2AA2UIConfig` controlling advertised extension parameters.

    Returns:
        Cloned `AgentCard` without mutating the caller's instance.

    Raises:
        TypeError: When `agent_card` is not an `AgentCard` or `config` is invalid.
    """
    raw_card: object = agent_card
    if not isinstance(raw_card, AgentCard):
        msg = f"Expected AgentCard instance, got {type(raw_card).__name__}"
        raise TypeError(msg)
    extension = build_a2ui_agent_extension(config)
    cloned = AgentCard()
    cloned.CopyFrom(agent_card)
    if any(existing.uri == A2UI_A2A_EXTENSION for existing in cloned.capabilities.extensions):
        return cloned
    cloned.capabilities.extensions.append(extension)
    return cloned


def parse_a2a_extension_headers(headers: "Mapping[str, Any] | Sequence[str]") -> "set[str]":
    """Parse requested extension URIs from `A2A-Extensions` and `X-A2A-Extensions`.

    Args:
        headers: Either a request headers mapping (checked case-insensitively and
            using `getall` when present) or a sequence of raw header value strings.

    Returns:
        Set of non-empty stripped extension URI strings.

    Raises:
        TypeError: When `headers` is neither a mapping nor a sequence of strings.
    """
    target_names = {HTTP_EXTENSION_HEADER.lower(), X_A2A_EXTENSION_HEADER.lower()}
    raw_values: list[str] = []
    raw_headers: object = headers
    if isinstance(raw_headers, Mapping):
        getall = getattr(raw_headers, "getall", None)
        if callable(getall):
            seen_keys: set[str] = set()
            for key in raw_headers:
                if isinstance(key, str):
                    lowered = key.lower()
                    if lowered in target_names and lowered not in seen_keys:
                        seen_keys.add(lowered)
                        raw_values.extend(str(item) for item in cast("Sequence[Any]", getall(key)))
        else:
            for key, value in raw_headers.items():
                if isinstance(key, str) and key.lower() in target_names:
                    if isinstance(value, str):
                        raw_values.append(value)
                    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
                        raw_values.extend(item for item in value if isinstance(item, str))
    elif isinstance(raw_headers, Sequence) and not isinstance(raw_headers, (str, bytes, bytearray)):
        for item in raw_headers:
            if not isinstance(item, str):
                msg = f"Header sequence entries must be strings, got {type(item).__name__}"
                raise TypeError(msg)
            raw_values.append(item)
    else:
        msg = f"Expected a headers mapping or sequence of strings, got {type(raw_headers).__name__}"
        raise TypeError(msg)
    return get_requested_extensions(raw_values)


def _extract_message_metadata_mapping(
    message: "Message | Mapping[str, Any] | None",
    *,
    key: str,
) -> "dict[str, Any] | None":
    if message is None:
        return None
    if isinstance(message, Message):
        message_dict: Mapping[str, Any] = _message_to_dict(message)
    elif isinstance(message, Mapping):
        message_dict = message
    else:
        return None
    metadata = message_dict.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    entry = metadata.get(key)
    if not isinstance(entry, Mapping):
        return None
    return copy.deepcopy(dict(entry))


def extract_a2a_a2ui_capabilities(message: "Message | Mapping[str, Any] | None") -> "dict[str, Any] | None":
    """Extract per-turn A2UI renderer capabilities from an A2A message's metadata.

    Args:
        message: `a2a.types.Message` protobuf message, mapping representation, or `None`.

    Returns:
        Deep copy of `metadata["a2uiRendererCapabilities"]` when present as a mapping,
        otherwise `None`.
    """
    return _extract_message_metadata_mapping(message, key=A2UI_RENDERER_CAPABILITIES_KEY)


def extract_a2a_a2ui_data_model(message: "Message | Mapping[str, Any] | None") -> "dict[str, Any] | None":
    """Extract synchronized A2UI renderer data model from an A2A message's metadata.

    Args:
        message: `a2a.types.Message` protobuf message, mapping representation, or `None`.

    Returns:
        Deep copy of `metadata["a2uiRendererDataModel"]` when present as a mapping,
        otherwise `None`.
    """
    return _extract_message_metadata_mapping(message, key=A2UI_RENDERER_DATA_MODEL_KEY)


def encode_a2ui_data_part(messages: "Sequence[A2UIMessage | Mapping[str, Any]]") -> "Part":
    """Validate and encode A2UI v1.0 messages into an A2A 1.0 `Part` (DataPart).

    Args:
        messages: Non-empty sequence of `A2UIMessage` envelopes or raw message mappings.

    Returns:
        A2A 1.0 `Part` protobuf message containing `data`, `media_type="application/a2ui+json"`,
        and `metadata["mimeType"] = "application/a2ui+json"`.

    Raises:
        ValueError: When `messages` is empty, not a sequence, or fails A2UI v1.0 validation.
    """
    is_seq = isinstance(messages, Sequence) and not isinstance(messages, (str, bytes, bytearray, memoryview, Mapping))
    if not is_seq or len(messages) == 0:
        msg = "messages must be a non-empty sequence of A2UIMessage or mapping objects"
        raise ValueError(msg)
    encoded_bytes = encode_a2ui_messages(messages)
    payload_list = decode_json(encoded_bytes)
    part = Part()
    ParseDict(
        {
            "data": payload_list,
            "mediaType": A2UI_A2A_MIME_TYPE,
            "metadata": {"mimeType": A2UI_A2A_MIME_TYPE},
        },
        part,
    )
    return part


def _part_to_dict(part: "Part | Mapping[str, Any]") -> "dict[str, Any]":
    if isinstance(part, Part):
        return _message_to_dict(part)
    if isinstance(part, Mapping):
        return dict(part)
    msg = f"Expected Part or mapping, got {type(part).__name__}"
    raise ValueError(msg)


def _extract_part_mime_type(part_dict: "Mapping[str, Any]") -> "str | None":
    for key in ("mediaType", "media_type"):
        raw = part_dict.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.split(";", 1)[0].strip().lower()
    metadata = part_dict.get("metadata")
    if isinstance(metadata, Mapping):
        raw_meta_mime = metadata.get("mimeType")
        if isinstance(raw_meta_mime, str) and raw_meta_mime.strip():
            return raw_meta_mime.split(";", 1)[0].strip().lower()
    return None


def is_a2ui_data_part(part: "Part | Mapping[str, Any]") -> "bool":
    """Return `True` if `part` is an A2A DataPart carrying `application/a2ui+json` content.

    Args:
        part: Candidate `a2a.types.Part` protobuf message or mapping representation.

    Returns:
        `True` when `part` carries `"data"` and its base MIME type is `application/a2ui+json`.
    """
    raw_part: object = part
    if not isinstance(raw_part, (Part, Mapping)):
        return False
    part_dict = _part_to_dict(part)
    if "data" not in part_dict:
        return False
    return _extract_part_mime_type(part_dict) == A2UI_A2A_MIME_TYPE


def decode_a2ui_data_part(part: "Part | Mapping[str, Any]") -> "list[A2UIMessage]":
    """Validate and decode an A2UI v1.0 A2A `Part` (DataPart) into `A2UIMessage` envelopes.

    Args:
        part: `a2a.types.Part` protobuf message or mapping carrying A2UI v1.0 data.

    Returns:
        List of validated `A2UIMessage` envelopes.

    Raises:
        ValueError: When `part` is not an A2UI DataPart or its payload fails A2UI v1.0 validation.
    """
    if not is_a2ui_data_part(part):
        msg = "Part is not a valid A2UI v1.0 DataPart"
        raise ValueError(msg)
    part_dict = _part_to_dict(part)
    raw_data = part_dict["data"]
    if isinstance(raw_data, Mapping):
        return decode_a2ui_messages([raw_data])
    if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes, bytearray, memoryview)):
        return decode_a2ui_messages(raw_data)
    msg = f"A2UI DataPart 'data' must be a list or mapping of messages, got {type(raw_data).__name__}"
    raise ValueError(msg)

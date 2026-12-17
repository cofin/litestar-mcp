"""Public helper types for MCP tool content blocks."""

import base64
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from litestar_mcp.core.serialization import encode_json

_CONTENT_BLOCK_REQUIRED_KEYS: "dict[str, frozenset[str]]" = {
    "text": frozenset({"text"}),
    "image": frozenset({"data", "mimeType"}),
    "audio": frozenset({"data", "mimeType"}),
    "resource_link": frozenset({"uri", "name"}),
    "resource": frozenset({"resource"}),
}
_STRUCTURED_CONTENT_UNSET = object()


@dataclass(frozen=True, slots=True)
class MCPInputRequiredResult:
    """Typed MCP multi-round-trip input request result.

    With ``MCPConfig.tool_request_state``, inline tool continuations keep
    application state on the server. Otherwise this value crosses an untrusted
    client boundary and the application must protect it.
    """

    input_requests: "dict[str, dict[str, Any]] | None" = None
    """Map of input request identifiers to client input request descriptors."""
    request_state: "str | None" = None
    """Opaque integrity-protected state token round-tripped through the client."""

    def to_result(self) -> "dict[str, Any]":
        """Return the MCP wire result."""
        result: dict[str, Any] = {"resultType": "input_required"}
        if self.input_requests is not None:
            result["inputRequests"] = self.input_requests
        if self.request_state is not None:
            result["requestState"] = self.request_state
        return result


@dataclass(frozen=True, kw_only=True)
class _ConfirmationRequired(MCPInputRequiredResult):
    """Server-only marker for a specific action's confirmation."""

    __slots__ = ("confirmation_id",)

    confirmation_id: str


@dataclass(frozen=True, slots=True)
class MCPResourceLink:
    """A tool-result content block linking to a fetchable MCP resource."""

    name: "str"
    """Logical resource name."""
    uri: "str"
    """Target MCP resource URI."""
    mime_type: "str | None" = None
    """Optional MIME type of the linked resource."""
    description: "str | None" = None
    """Optional human- or LLM-readable description of the linked resource."""
    title: "str | None" = None
    """Optional display title for the resource link."""
    size: "int | None" = None
    """Optional size of the linked resource in bytes."""
    annotations: "dict[str, Any] | None" = None
    """Optional MCP content annotations attached to the resource link."""
    meta: "dict[str, Any] | None" = None
    """Optional `_meta` dictionary emitted on the content block."""

    def to_content_block(self) -> "dict[str, Any]":
        """Return the MCP ``resource_link`` content block."""
        block: dict[str, Any] = {"type": "resource_link", "name": self.name, "uri": self.uri}
        if self.mime_type is not None:
            block["mimeType"] = self.mime_type
        if self.description is not None:
            block["description"] = self.description
        if self.title is not None:
            block["title"] = self.title
        if self.size is not None:
            block["size"] = self.size
        if self.annotations is not None:
            block["annotations"] = self.annotations
        if self.meta is not None:
            block["_meta"] = self.meta
        return block


@dataclass(frozen=True, slots=True)
class MCPBlobResource:
    """A tool-result embedded resource backed by bytes."""

    uri: "str"
    """Canonical URI identifying the embedded binary resource."""
    data: "bytes | bytearray | memoryview"
    """Raw binary payload encoded as base64 in the MCP content block."""
    mime_type: "str" = "application/octet-stream"
    """MIME type of the binary payload."""
    annotations: "dict[str, Any] | None" = None
    """Optional MCP annotations attached to the embedded resource."""
    meta: "dict[str, Any] | None" = None
    """Optional `_meta` dictionary emitted on the embedded resource."""

    def to_content_block(self, *, max_blob_bytes: "int | None" = None) -> "dict[str, Any]":
        """Return the MCP embedded resource content block.

        Args:
            max_blob_bytes: Optional byte limit enforced before base64 encoding.
        """
        payload = bytes(self.data)
        enforce_blob_size(len(payload), max_blob_bytes=max_blob_bytes)
        resource: dict[str, Any] = {
            "uri": self.uri,
            "mimeType": self.mime_type,
            "blob": base64.b64encode(payload).decode("ascii"),
        }
        if self.annotations is not None:
            resource["annotations"] = self.annotations
        if self.meta is not None:
            resource["_meta"] = self.meta
        return {"type": "resource", "resource": resource}


@dataclass(frozen=True, slots=True)
class MCPToolResult:
    """A complete MCP tool result with explicit content blocks."""

    content: "Any"
    """One or more content blocks (or values normalized into content blocks)."""
    structured_content: "Any" = _STRUCTURED_CONTENT_UNSET
    """Optional structured JSON payload emitted under `structuredContent`."""
    is_error: "bool" = False
    """Whether the tool result represents an execution error (`isError`)."""
    meta: "dict[str, Any] | None" = None
    """Optional `_meta` dictionary emitted on the tool result."""

    def to_result(self, *, max_blob_bytes: "int | None" = None) -> "dict[str, Any]":
        """Return the MCP ``tools/call`` result object."""
        result: dict[str, Any] = {
            "content": normalize_content_blocks(self.content, max_blob_bytes=max_blob_bytes),
            "isError": self.is_error,
        }
        if self.structured_content is not _STRUCTURED_CONTENT_UNSET:
            result["structuredContent"] = self.structured_content
        if self.meta is not None:
            result["_meta"] = dict(self.meta)
        return result


@dataclass(frozen=True, slots=True)
class PromptMessage:
    """An MCP ``PromptMessage`` with a ``user`` or ``assistant`` role and one content block."""

    role: "Literal['user', 'assistant']"
    """Message speaker role (`"user"` or `"assistant"`)."""
    content: "dict[str, Any]"
    """MCP content block dictionary for the prompt message."""

    def __post_init__(self) -> "None":
        if self.role not in {"user", "assistant"}:
            msg = f"MCP prompt roles are 'user' or 'assistant', got {self.role!r}"  # type: ignore[unreachable]
            raise ValueError(msg)

    @classmethod
    def user(cls, text: "str") -> "PromptMessage":
        """Create a user text message."""
        return cls(role="user", content={"type": "text", "text": text})

    @classmethod
    def assistant(cls, text: "str") -> "PromptMessage":
        """Create an assistant text message."""
        return cls(role="assistant", content={"type": "text", "text": text})

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Return the wire dictionary."""
        return {"role": self.role, "content": dict(self.content)}


def enforce_blob_size(size: "int", *, max_blob_bytes: "int | None") -> "None":
    """Raise when ``size`` exceeds the configured blob cap."""
    if max_blob_bytes is not None and size > max_blob_bytes:
        msg = f"blob size {size} exceeds configured max_blob_bytes {max_blob_bytes}"
        raise ValueError(msg)


def is_content_block(value: "Any") -> "bool":
    """Return whether ``value`` already looks like an MCP content block."""
    if not isinstance(value, dict):
        return False
    variant = value.get("type")
    required = _CONTENT_BLOCK_REQUIRED_KEYS.get(variant) if isinstance(variant, str) else None
    return required is not None and required.issubset(value.keys())


def normalize_content_blocks(value: "Any", *, max_blob_bytes: "int | None" = None) -> "list[dict[str, Any]]":
    """Normalize helper objects, strings, and content-block dicts."""
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray, memoryview, dict)):
        return [normalize_content_block(item, max_blob_bytes=max_blob_bytes) for item in value]
    return [normalize_content_block(value, max_blob_bytes=max_blob_bytes)]


def normalize_content_block(value: "Any", *, max_blob_bytes: "int | None" = None) -> "dict[str, Any]":
    """Normalize one value to an MCP content block."""
    if isinstance(value, MCPResourceLink):
        return value.to_content_block()
    if isinstance(value, MCPBlobResource):
        return value.to_content_block(max_blob_bytes=max_blob_bytes)
    if is_content_block(value):
        block = dict(value)
        _enforce_dict_blob_size(block, max_blob_bytes=max_blob_bytes)
        return block
    if isinstance(value, str):
        return {"type": "text", "text": value}
    return {"type": "text", "text": encode_json(value).decode("utf-8")}


def _enforce_base64_blob_size(encoded: "str", *, max_blob_bytes: "int") -> "None":
    """Validate base64 payload size against `max_blob_bytes` before decoding."""
    stripped = "".join(encoded.split()) if any(ch.isspace() for ch in encoded) else encoded
    max_encoded_len = ((max_blob_bytes + 2) // 3) * 4
    if len(stripped) > max_encoded_len:
        enforce_blob_size(max((len(stripped) * 3) // 4, max_blob_bytes + 1), max_blob_bytes=max_blob_bytes)
    try:
        size = len(base64.b64decode(stripped, validate=True))
    except ValueError as exc:
        msg = "Invalid base64 payload in MCP content block"
        raise ValueError(msg) from exc
    enforce_blob_size(size, max_blob_bytes=max_blob_bytes)


def _enforce_dict_blob_size(block: "dict[str, Any]", *, max_blob_bytes: "int | None") -> "None":
    if max_blob_bytes is None:
        return
    variant = block.get("type")
    if variant == "resource":
        resource = block.get("resource")
        if not isinstance(resource, dict):
            return
        payload = resource.get("blob")
    elif variant in {"image", "audio"}:
        payload = block.get("data")
    else:
        return
    if not isinstance(payload, str):
        return
    _enforce_base64_blob_size(payload, max_blob_bytes=max_blob_bytes)


__all__ = (
    "MCPBlobResource",
    "MCPInputRequiredResult",
    "MCPResourceLink",
    "MCPToolResult",
    "PromptMessage",
    "enforce_blob_size",
    "is_content_block",
    "normalize_content_block",
    "normalize_content_blocks",
)

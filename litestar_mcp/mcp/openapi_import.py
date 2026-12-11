"""OpenAPI 3.x specification importer exposing REST operations as MCP tools."""

import math
import posixpath
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import msgspec
import yaml
from litestar.exceptions import SerializationException

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import (
    OutboundURLPolicy,
    resolve_and_validate_url,
    validate_outbound_url,
)
from litestar_mcp.mcp.providers import ToolDescriptor

if TYPE_CHECKING:
    from litestar_mcp.mcp.providers import (
        PromptDescriptor,
        ResourceDescriptor,
        ResourceTemplateDescriptor,
    )
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "OpenAPIImportConfig",
    "OpenAPIProvider",
    "import_openapi",
    "resolve_openapi_refs",
)

_DEFAULT_TIMEOUT = 30.0
_DEFAULT_MAX_REF_DEPTH = 16
_DEFAULT_MAX_REF_RESOLUTIONS = 256
_DEFAULT_MAX_SPEC_BYTES = 5 * 1024 * 1024
_DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_DEFAULT_INCLUDE_METHODS: tuple[str, ...] = ("GET", "HEAD", "QUERY", "POST", "PUT", "PATCH", "DELETE")
_KNOWN_HTTP_METHODS = frozenset({"GET", "HEAD", "QUERY", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"})
_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "QUERY"})
_MUTATING_METHODS = frozenset({"POST", "PATCH"})
_FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
        "cookie",
    }
)
_PROPERTY_MAP_KEYS = frozenset({"properties", "patternProperties", "dependentSchemas"})
_REMOTE_URL_PREFIXES = ("http://", "https://", "file://")
_OPENAPI_3X_RE = re.compile(r"^3\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.-]+)?$")
_TEMPLATE_VAR_RE = re.compile(r"\{([^{}]+)\}")
_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9]+")
_ARRAY_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_HTTP_SUCCESS_MIN = 200
_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400


class OpenAPIImportConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Configuration governing OpenAPI 3.x tool generation and HTTP execution."""

    base_url: str | None = None
    """Explicit target base URL overriding `spec['servers'][0]['url']`."""
    url_policy: OutboundURLPolicy = msgspec.field(default_factory=OutboundURLPolicy)
    """Fail-closed SSRF and host allowlist policy applied to the target API."""
    include_operations: tuple[str, ...] | None = None
    """Optional allowlist of operation names."""
    exclude_operations: tuple[str, ...] | None = None
    """Optional denylist of operation names."""
    include_tags: tuple[str, ...] | None = None
    """Optional allowlist of OpenAPI operation tags."""
    exclude_tags: tuple[str, ...] | None = None
    """Optional denylist of OpenAPI operation tags."""
    include_methods: tuple[str, ...] = _DEFAULT_INCLUDE_METHODS
    """HTTP methods converted into MCP tools."""
    headers: dict[str, str] = msgspec.field(default_factory=dict)
    """Static HTTP headers sent with outbound API requests."""
    timeout: float = _DEFAULT_TIMEOUT
    """Positive finite request timeout in seconds."""
    max_ref_depth: int = _DEFAULT_MAX_REF_DEPTH
    """Maximum nested local `$ref` recursion depth."""
    max_ref_resolutions: int = _DEFAULT_MAX_REF_RESOLUTIONS
    """Maximum total `$ref` expansions per OpenAPI document."""
    max_spec_bytes: int = _DEFAULT_MAX_SPEC_BYTES
    """Maximum raw JSON or YAML spec byte length accepted before parsing."""
    max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES
    """Maximum HTTP response body bytes buffered per tool call."""

    def __post_init__(self) -> "None":
        """Validate numeric bounds on configuration fields."""
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            msg = "timeout must be a positive finite number of seconds"
            raise ValueError(msg)
        _validate_non_negative_int(self.max_ref_depth, field_name="max_ref_depth")
        _validate_non_negative_int(self.max_ref_resolutions, field_name="max_ref_resolutions")
        _validate_positive_int(self.max_spec_bytes, field_name="max_spec_bytes")
        _validate_positive_int(self.max_response_bytes, field_name="max_response_bytes")
        _normalize_str_sequence(self.include_operations, param_name="include_operations")
        _normalize_str_sequence(self.exclude_operations, param_name="exclude_operations")
        _normalize_str_sequence(self.include_tags, param_name="include_tags")
        _normalize_str_sequence(self.exclude_tags, param_name="exclude_tags")
        _normalize_str_sequence(self.include_methods, param_name="include_methods")


class _RefBudget:
    """Mutable counter tracking total `$ref` expansions across a document."""

    __slots__ = ("count", "max_resolutions")

    def __init__(self, max_resolutions: "int") -> "None":
        """Initialize the budget with an upper bound on `$ref` expansions."""
        self.count = 0
        self.max_resolutions = max_resolutions

    def consume(self, ref: "str") -> "None":
        """Increment resolution count and fail if `max_resolutions` is exceeded."""
        self.count += 1
        if self.count > self.max_resolutions:
            msg = f"OpenAPI $ref resolution exceeded limit of {self.max_resolutions} at {ref!r}"
            raise ValueError(msg)


class _ParameterBinding(msgspec.Struct, frozen=True, kw_only=True):
    """Compiled mapping between an MCP tool argument and an HTTP parameter location."""

    arg_name: str
    wire_name: str
    location: str
    required: bool


class _OperationBinding(msgspec.Struct, frozen=True, kw_only=True):
    """Compiled OpenAPI operation ready for MCP tool advertisement and HTTP dispatch."""

    descriptor: ToolDescriptor
    method: str
    path_template: str
    path_params: tuple[_ParameterBinding, ...]
    query_params: tuple[_ParameterBinding, ...]
    header_params: tuple[_ParameterBinding, ...]
    body_param: _ParameterBinding | None
    body_content_type: str | None


def _validate_non_negative_int(value: "int", *, field_name: "str") -> "None":
    """Validate that `value` is a non-negative non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = f"{field_name} must be a non-negative integer"
        raise ValueError(msg)


def _validate_positive_int(value: "int", *, field_name: "str") -> "None":
    """Validate that `value` is a positive non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{field_name} must be a positive integer"
        raise ValueError(msg)


def _normalize_str_sequence(values: "Sequence[str] | None", *, param_name: "str") -> "tuple[str, ...] | None":
    """Validate an optional sequence of strings, rejecting bare `str` or `bytes`."""
    if values is None:
        return None
    raw_values: Any = values
    if isinstance(raw_values, (str, bytes, bytearray)):
        msg = f"{param_name} must be a sequence of strings, not {type(raw_values).__name__}"
        raise TypeError(msg)
    items: list[str] = []
    for raw_item in raw_values:
        item: Any = raw_item
        if not isinstance(item, str):
            msg = f"{param_name} entries must be strings, got {type(item).__name__}"
            raise TypeError(msg)
        items.append(item)
    return tuple(items)


def _validate_header_pair(header_name: "str", header_value: "str") -> "None":
    """Reject CR, LF, NUL, colons, or whitespace in outbound HTTP header names and control chars in values."""
    raw_name: Any = header_name
    if not isinstance(raw_name, str):
        msg = f"HTTP header name must be a string, got {type(raw_name).__name__}"
        raise TypeError(msg)
    if (
        not raw_name
        or raw_name != raw_name.strip()
        or ":" in raw_name
        or any(ch.isspace() for ch in raw_name)
        or any(ch in raw_name for ch in ("\r", "\n", "\x00"))
    ):
        msg = f"Invalid outbound HTTP header name: {raw_name!r}"
        raise ValueError(msg)
    raw_value: Any = header_value
    if not isinstance(raw_value, str):
        msg = f"HTTP header {raw_name!r} value must be a string, got {type(raw_value).__name__}"
        raise TypeError(msg)
    if any(ch in raw_value for ch in ("\r", "\n", "\x00")):
        msg = f"Outbound HTTP header {raw_name!r} contains disallowed control characters"
        raise ValueError(msg)


def _resolve_json_pointer(ref: "str", document: "Mapping[str, Any]") -> "Any":
    """Resolve an RFC 6901 local JSON Pointer starting with `#/` inside `document`."""
    if not ref.startswith("#/"):
        msg = f"External or non-local OpenAPI $ref is not permitted: {ref!r}"
        raise ValueError(msg)
    current: Any = document
    for raw_token in ref[2:].split("/"):
        token = urllib.parse.unquote(raw_token).replace("~1", "/").replace("~0", "~")
        if isinstance(current, Mapping):
            if token not in current:
                msg = f"Unresolved OpenAPI $ref pointer: {ref!r}"
                raise ValueError(msg)
            current = current[token]
            continue
        if isinstance(current, (list, tuple)):
            if not _ARRAY_INDEX_RE.fullmatch(token):
                msg = f"Invalid array index {token!r} in OpenAPI $ref pointer: {ref!r}"
                raise ValueError(msg)
            index = int(token)
            if index >= len(current):
                msg = f"Out-of-range array index {index} in OpenAPI $ref pointer: {ref!r}"
                raise ValueError(msg)
            current = current[index]
            continue
        msg = f"Unresolved OpenAPI $ref pointer: {ref!r}"
        raise ValueError(msg)
    return current


def _resolve_ref_mapping(
    node: "Mapping[str, Any]",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
    depth: "int",
    active_refs: "frozenset[str]",
) -> "Any":
    """Resolve a mapping node containing a `$ref` keyword while preserving OpenAPI 3.1 siblings."""
    ref = node["$ref"]
    if not isinstance(ref, str) or not ref.startswith("#/"):
        msg = f"External or non-local OpenAPI $ref is not permitted: {ref!r}"
        raise ValueError(msg)
    siblings = {
        key: _resolve_node(
            val,
            document,
            max_depth=max_depth,
            budget=budget,
            depth=depth,
            active_refs=active_refs | {ref},
            is_property_map=key in _PROPERTY_MAP_KEYS,
        )
        for key, val in node.items()
        if key != "$ref"
    }
    if ref in active_refs or depth >= max_depth:
        fallback: dict[str, Any] = {"type": "object"}
        fallback.update(siblings)
        return fallback
    budget.consume(ref)
    target = _resolve_json_pointer(ref, document)
    resolved_target = _resolve_node(
        target,
        document,
        max_depth=max_depth,
        budget=budget,
        depth=depth + 1,
        active_refs=active_refs | {ref},
        is_property_map=False,
    )
    if isinstance(resolved_target, Mapping):
        merged = dict(resolved_target)
        merged.update(siblings)
        return merged
    return resolved_target


def _resolve_node(
    node: "Any",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
    depth: "int",
    active_refs: "frozenset[str]",
    is_property_map: "bool",
) -> "Any":
    """Recursively resolve local `$ref` nodes into a fresh deep-copied structure."""
    if isinstance(node, Mapping):
        if not is_property_map and "$ref" in node:
            return _resolve_ref_mapping(
                node,
                document,
                max_depth=max_depth,
                budget=budget,
                depth=depth,
                active_refs=active_refs,
            )
        return {
            key: _resolve_node(
                val,
                document,
                max_depth=max_depth,
                budget=budget,
                depth=depth,
                active_refs=active_refs,
                is_property_map=(not is_property_map and key in _PROPERTY_MAP_KEYS),
            )
            for key, val in node.items()
        }
    if isinstance(node, (list, tuple)):
        return [
            _resolve_node(
                item,
                document,
                max_depth=max_depth,
                budget=budget,
                depth=depth,
                active_refs=active_refs,
                is_property_map=False,
            )
            for item in node
        ]
    return node


def resolve_openapi_refs(
    node: "Any",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int" = _DEFAULT_MAX_REF_DEPTH,
    max_resolutions: "int" = _DEFAULT_MAX_REF_RESOLUTIONS,
) -> "Any":
    """Resolve local `#/` JSON Pointer `$ref` nodes inside an OpenAPI structure.

    Accepts only local JSON Pointer references starting with `#/`, unescapes
    RFC 6901 `~1` and `~0` tokens, overlays OpenAPI 3.1 sibling keys onto
    resolved mappings, rejects external `$ref` values or unresolved pointers
    with `ValueError`, enforces `max_resolutions`, and breaks recursive cycles
    or recursion deeper than `max_depth` with `{"type": "object"}`.

    Args:
        node: OpenAPI schema, parameter, path item, or arbitrary node to expand.
        document: Root OpenAPI 3.x document mapping used to resolve pointers.
        max_depth: Maximum nested local `$ref` recursion depth.
        max_resolutions: Maximum total `$ref` expansions permitted.

    Returns:
        A deep-copied node with local `$ref` pointers expanded.

    Raises:
        ValueError: On external `$ref`, missing pointer target, or exceeded budget.
    """
    _validate_non_negative_int(max_depth, field_name="max_depth")
    _validate_non_negative_int(max_resolutions, field_name="max_resolutions")
    budget = _RefBudget(max_resolutions)
    return _resolve_node(
        node,
        document,
        max_depth=max_depth,
        budget=budget,
        depth=0,
        active_refs=frozenset(),
        is_property_map=False,
    )


def _parse_raw_spec_bytes(raw_bytes: "bytes") -> "dict[str, Any]":
    """Decode raw UTF-8 JSON or YAML bytes into a top-level mapping."""
    stripped = raw_bytes.lstrip()
    if stripped.startswith(b"{"):
        try:
            decoded_json = decode_json(raw_bytes)
        except (SerializationException, msgspec.DecodeError, ValueError):
            decoded_json = None
        else:
            if isinstance(decoded_json, Mapping):
                return dict(decoded_json)
            msg = "OpenAPI specification must decode to a mapping object"
            raise ValueError(msg)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"OpenAPI specification is not valid UTF-8: {exc}"
        raise ValueError(msg) from exc
    try:
        decoded_yaml = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        msg = f"Failed to parse OpenAPI specification: {exc}"
        raise ValueError(msg) from exc
    if decoded_yaml is None or not isinstance(decoded_yaml, Mapping):
        msg = "OpenAPI specification must decode to a mapping object"
        raise ValueError(msg)
    return dict(decoded_yaml)


def _load_openapi_document(
    spec: "Mapping[str, Any] | str | bytes | Path",
    *,
    max_spec_bytes: "int",
) -> "dict[str, Any]":
    """Load an OpenAPI document from a mapping, JSON/YAML text or bytes, or local `Path`."""
    raw_spec: Any = spec
    if isinstance(raw_spec, Mapping):
        return dict(raw_spec)
    if isinstance(raw_spec, Path):
        stat_result = raw_spec.stat()
        if not raw_spec.is_file():
            msg = f"OpenAPI specification path is not a regular file: {raw_spec}"
            raise ValueError(msg)
        if stat_result.st_size > max_spec_bytes:
            msg = f"OpenAPI specification size ({stat_result.st_size} bytes) exceeds max_spec_bytes ({max_spec_bytes})"
            raise ValueError(msg)
        with raw_spec.open("rb") as handle:
            raw_bytes = handle.read(max_spec_bytes + 1)
        if len(raw_bytes) > max_spec_bytes:
            msg = f"OpenAPI specification exceeded max_spec_bytes ({max_spec_bytes})"
            raise ValueError(msg)
        return _parse_raw_spec_bytes(raw_bytes)
    if isinstance(raw_spec, (bytes, bytearray)):
        if len(raw_spec) > max_spec_bytes:
            msg = f"OpenAPI specification size ({len(raw_spec)} bytes) exceeds max_spec_bytes ({max_spec_bytes})"
            raise ValueError(msg)
        return _parse_raw_spec_bytes(bytes(raw_spec))
    if isinstance(raw_spec, str):
        cleaned = raw_spec.strip()
        if cleaned.lower().startswith(_REMOTE_URL_PREFIXES):
            msg = "Remote OpenAPI specification URLs are not fetched; pass a mapping, raw JSON/YAML, or local Path"
            raise ValueError(msg)
        encoded = raw_spec.encode("utf-8")
        if len(encoded) > max_spec_bytes:
            msg = f"OpenAPI specification size ({len(encoded)} bytes) exceeds max_spec_bytes ({max_spec_bytes})"
            raise ValueError(msg)
        return _parse_raw_spec_bytes(encoded)
    msg = f"OpenAPI spec must be a mapping, str, bytes, or Path, got {type(raw_spec).__name__}"
    raise TypeError(msg)


def _validate_openapi_document(document: "Mapping[str, Any]") -> "None":
    """Validate that `document` is an OpenAPI 3.x document containing a `paths` mapping."""
    raw_version = document.get("openapi")
    if not isinstance(raw_version, str) or not _OPENAPI_3X_RE.fullmatch(raw_version.strip()):
        swagger_version = document.get("swagger")
        if swagger_version is not None:
            msg = f"Unsupported Swagger version {swagger_version!r}; OpenAPI 3.x is required"
            raise ValueError(msg)
        msg = f"Missing or unsupported OpenAPI version {raw_version!r}; OpenAPI 3.x is required"
        raise ValueError(msg)
    paths = document.get("paths")
    if paths is None or not isinstance(paths, Mapping):
        msg = "OpenAPI specification must define a 'paths' mapping"
        raise ValueError(msg)


def _substitute_server_variables(server_url: "str", variables: "Any") -> "str":
    """Substitute OpenAPI server URL `{var}` placeholders using variable defaults."""
    var_map: Mapping[str, Any] = variables if isinstance(variables, Mapping) else {}

    def _replace(match: "re.Match[str]") -> "str":
        var_name = match.group(1)
        var_entry = var_map.get(var_name)
        if var_entry is None or not isinstance(var_entry, Mapping):
            msg = f"OpenAPI server URL variable {var_name!r} has no definition"
            raise ValueError(msg)
        default_val = var_entry.get("default")
        if not isinstance(default_val, str) or not default_val:
            msg = f"OpenAPI server URL variable {var_name!r} has no string default"
            raise ValueError(msg)
        return default_val

    substituted = _TEMPLATE_VAR_RE.sub(_replace, server_url)
    if "{" in substituted or "}" in substituted:
        msg = f"OpenAPI server URL contains unresolved template braces: {substituted!r}"
        raise ValueError(msg)
    return substituted


def _resolve_base_url(document: "Mapping[str, Any]", config: "OpenAPIImportConfig") -> "str":
    """Resolve and validate the target API base URL against `config.url_policy`."""
    if config.base_url is not None:
        raw_base = config.base_url.strip()
        if not raw_base:
            msg = "base_url must be a non-empty URL string"
            raise ValueError(msg)
    else:
        servers = document.get("servers")
        if not isinstance(servers, (list, tuple)) or not servers or not isinstance(servers[0], Mapping):
            msg = "OpenAPI specification must provide config.base_url or a non-empty servers[0].url"
            raise ValueError(msg)
        raw_server_url = servers[0].get("url")
        if not isinstance(raw_server_url, str) or not raw_server_url.strip():
            msg = "OpenAPI servers[0].url must be a non-empty string"
            raise ValueError(msg)
        raw_base = _substitute_server_variables(raw_server_url.strip(), servers[0].get("variables"))
    validated = validate_outbound_url(raw_base, policy=config.url_policy)
    parsed = urllib.parse.urlsplit(validated)
    if parsed.query:
        msg = "OpenAPI base URL must not contain a query string"
        raise ValueError(msg)
    return validated


def _infer_method_annotations(method: "str") -> "dict[str, Any] | None":
    """Infer MCP `ToolAnnotations` hints from an HTTP method matching `infer_http_method_annotations`."""
    upper = method.upper()
    if upper in _READ_ONLY_METHODS:
        return {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
    if upper == "PUT":
        return {"readOnlyHint": False, "idempotentHint": True}
    if upper == "DELETE":
        return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}
    if upper in _MUTATING_METHODS:
        return {"readOnlyHint": False}
    return None


def _derive_base_operation_name(method: "str", path_template: "str", operation: "Mapping[str, Any]") -> "str":
    """Derive a base MCP tool name from `operationId` or `(method, path_template)`."""
    raw_op_id = operation.get("operationId")
    if isinstance(raw_op_id, str) and raw_op_id.strip():
        return raw_op_id.strip()
    cleaned_path = _NON_IDENT_RE.sub("_", path_template).strip("_").lower()
    return f"{method.lower()}_{cleaned_path}" if cleaned_path else method.lower()


def _deduplicate_name(candidate: "str", seen_names: "set[str]") -> "str":
    """Return `candidate` or a unique suffixed variant and record it in `seen_names`."""
    if candidate not in seen_names:
        seen_names.add(candidate)
        return candidate
    suffix = 2
    while f"{candidate}_{suffix}" in seen_names:
        suffix += 1
    unique = f"{candidate}_{suffix}"
    seen_names.add(unique)
    return unique


def _allocate_arg_name(base_name: "str", prefix: "str | None", used_names: "set[str]") -> "str":
    """Allocate a unique MCP argument name, disambiguating collisions with `<location>_<name>`."""
    candidate = base_name if base_name not in used_names else (f"{prefix}_{base_name}" if prefix else base_name)
    return _deduplicate_name(candidate, used_names)


def _resolve_shallow_path_item(
    raw_path_item: "Mapping[str, Any]",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
) -> "Mapping[str, Any]":
    """Resolve local `$ref` chains on a path item object without expanding unused response schemas."""
    current: Mapping[str, Any] = raw_path_item
    active_refs: set[str] = set()
    depth = 0
    while "$ref" in current:
        ref = current["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            msg = f"External or non-local OpenAPI $ref is not permitted: {ref!r}"
            raise ValueError(msg)
        siblings = {k: v for k, v in current.items() if k != "$ref"}
        if ref in active_refs or depth >= max_depth:
            return siblings
        budget.consume(ref)
        target = _resolve_json_pointer(ref, document)
        if target is None or not isinstance(target, Mapping):
            msg = f"OpenAPI path item $ref did not resolve to a mapping: {ref!r}"
            raise ValueError(msg)
        active_refs.add(ref)
        depth += 1
        merged = dict(target)
        merged.update(siblings)
        current = merged
    return current


def _resolve_parameter_list(
    raw_list: "Any",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
) -> "list[dict[str, Any]]":
    """Expand local `$ref` entries in a list of OpenAPI parameter objects."""
    if not isinstance(raw_list, list):
        return []
    resolved_items: list[dict[str, Any]] = []
    for raw_param in raw_list:
        resolved = _resolve_node(
            raw_param,
            document,
            max_depth=max_depth,
            budget=budget,
            depth=0,
            active_refs=frozenset(),
            is_property_map=False,
        )
        if not isinstance(resolved, Mapping):
            continue
        raw_name = resolved.get("name")
        raw_in = resolved.get("in")
        if not isinstance(raw_name, str) or not raw_name or not isinstance(raw_in, str):
            continue
        location = raw_in.lower()
        if location not in {"path", "query", "header"}:
            continue
        resolved_items.append(dict(resolved))
    return resolved_items


def _merge_operation_parameters(
    resolved_path_params: "Sequence[dict[str, Any]]",
    operation: "Mapping[str, Any]",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
) -> "list[dict[str, Any]]":
    """Merge path-item and operation parameters with operation parameters overriding defaults."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    op_params = _resolve_parameter_list(
        operation.get("parameters"),
        document,
        max_depth=max_depth,
        budget=budget,
    )
    for param in (*resolved_path_params, *op_params):
        location = str(param["in"]).lower()
        raw_name = str(param["name"])
        dedup_name = raw_name.lower() if location == "header" else raw_name
        merged[(location, dedup_name)] = param
    return list(merged.values())


def _extract_json_request_body(
    operation: "Mapping[str, Any]",
    document: "Mapping[str, Any]",
    *,
    max_depth: "int",
    budget: "_RefBudget",
) -> "tuple[dict[str, Any], str, bool] | None":
    """Extract JSON request body schema, media type, and required flag when present."""
    raw_body = operation.get("requestBody")
    if raw_body is None:
        return None
    resolved_body = _resolve_node(
        raw_body,
        document,
        max_depth=max_depth,
        budget=budget,
        depth=0,
        active_refs=frozenset(),
        is_property_map=False,
    )
    if not isinstance(resolved_body, Mapping):
        return None
    content = resolved_body.get("content")
    if not isinstance(content, Mapping):
        return None
    selected_media_type: str | None = None
    selected_entry: Mapping[str, Any] | None = None
    for raw_media_type, media_entry in content.items():
        if not isinstance(raw_media_type, str) or not isinstance(media_entry, Mapping):
            continue
        normalized = raw_media_type.split(";", 1)[0].strip().lower()
        if normalized == "application/json":
            selected_media_type = normalized
            selected_entry = media_entry
            break
        if selected_media_type is None and normalized.endswith("+json"):
            selected_media_type = normalized
            selected_entry = media_entry
    if selected_media_type is None or selected_entry is None:
        return None
    raw_schema = selected_entry.get("schema")
    body_schema: dict[str, Any] = dict(raw_schema) if isinstance(raw_schema, Mapping) else {"type": "object"}
    body_desc = resolved_body.get("description")
    if isinstance(body_desc, str) and body_desc.strip() and "description" not in body_schema:
        body_schema["description"] = body_desc.strip()
    return body_schema, selected_media_type, bool(resolved_body.get("required", False))


def _parameter_schema(param: "Mapping[str, Any]") -> "dict[str, Any]":
    """Build a JSON Schema property dict for a resolved OpenAPI parameter."""
    raw_schema = param.get("schema")
    schema: dict[str, Any] = dict(raw_schema) if isinstance(raw_schema, Mapping) else {"type": "string"}
    raw_desc = param.get("description")
    if isinstance(raw_desc, str) and raw_desc.strip():
        schema["description"] = raw_desc.strip()
    return schema


def _should_include_operation(
    tool_name: "str",
    op_tags: "tuple[str, ...]",
    config: "OpenAPIImportConfig",
) -> "bool":
    """Return `True` when an operation passes configured operation and tag filters."""
    if config.include_operations is not None and tool_name not in config.include_operations:
        return False
    if config.exclude_operations is not None and tool_name in config.exclude_operations:
        return False
    if config.include_tags is not None and not (set(op_tags) & set(config.include_tags)):
        return False
    return not (config.exclude_tags is not None and set(op_tags) & set(config.exclude_tags))


def _bind_location_params(
    params: "Sequence[dict[str, Any]]",
    *,
    location: "str",
    prefix: "str | None",
    force_required: "bool",
    used_names: "set[str]",
    properties: "dict[str, Any]",
    required: "list[str]",
) -> "tuple[_ParameterBinding, ...]":
    """Bind parameters for a single HTTP location into `properties`, `required`, and bindings."""
    bindings: list[_ParameterBinding] = []
    for param in params:
        wire_name = str(param["name"])
        arg_name = _allocate_arg_name(wire_name, prefix, used_names)
        is_required = True if force_required else bool(param.get("required", False))
        properties[arg_name] = _parameter_schema(param)
        if is_required:
            required.append(arg_name)
        bindings.append(
            _ParameterBinding(
                arg_name=arg_name,
                wire_name=wire_name,
                location=location,
                required=is_required,
            )
        )
    return tuple(bindings)


def _group_parameters_by_location(
    merged_params: "Sequence[dict[str, Any]]",
    path_template: "str",
) -> "tuple[dict[str, list[dict[str, Any]]], set[str]]":
    """Partition merged parameters by HTTP location and synthesize undeclared path template vars."""
    by_location: dict[str, list[dict[str, Any]]] = {"path": [], "query": [], "header": []}
    declared_path_names: set[str] = set()
    for param in merged_params:
        location = str(param["in"]).lower()
        by_location[location].append(param)
        if location == "path":
            declared_path_names.add(str(param["name"]))

    for template_var in _TEMPLATE_VAR_RE.findall(path_template):
        if template_var not in declared_path_names:
            by_location["path"].append(
                {
                    "name": template_var,
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            )
            declared_path_names.add(template_var)
    return by_location, declared_path_names


def _validate_path_template(path_template: "str") -> "None":
    """Reject traversal segments, query/fragment delimiters, and backslashes in OpenAPI path templates."""
    if "?" in path_template or "#" in path_template or "\\" in path_template:
        msg = f"OpenAPI path template contains disallowed '?', '#', or backslash: {path_template!r}"
        raise ValueError(msg)
    for segment in path_template.split("/"):
        decoded = urllib.parse.unquote(segment)
        if segment in {".", ".."} or decoded in {".", ".."}:
            msg = f"OpenAPI path template contains disallowed traversal segment: {path_template!r}"
            raise ValueError(msg)


def _compile_operation(
    *,
    method: "str",
    path_template: "str",
    resolved_path_params: "Sequence[dict[str, Any]]",
    operation: "Mapping[str, Any]",
    document: "Mapping[str, Any]",
    tool_name: "str",
    op_tags: "tuple[str, ...]",
    api_version: "str | None",
    provider_name: "str",
    max_depth: "int",
    budget: "_RefBudget",
) -> "_OperationBinding":
    """Compile one OpenAPI operation into a `ToolDescriptor` and parameter bindings."""
    _validate_path_template(path_template)
    merged_params = _merge_operation_parameters(
        resolved_path_params,
        operation,
        document,
        max_depth=max_depth,
        budget=budget,
    )
    body_info = _extract_json_request_body(
        operation,
        document,
        max_depth=max_depth,
        budget=budget,
    )
    by_location, declared_path_names = _group_parameters_by_location(merged_params, path_template)

    properties: dict[str, Any] = {}
    required: list[str] = []
    used_names: set[str] = set()
    if body_info is not None and "body" not in declared_path_names:
        used_names.add("body")

    path_bindings = _bind_location_params(
        by_location["path"],
        location="path",
        prefix=None,
        force_required=True,
        used_names=used_names,
        properties=properties,
        required=required,
    )
    query_bindings = _bind_location_params(
        by_location["query"],
        location="query",
        prefix="query",
        force_required=False,
        used_names=used_names,
        properties=properties,
        required=required,
    )
    header_bindings = _bind_location_params(
        by_location["header"],
        location="header",
        prefix="header",
        force_required=False,
        used_names=used_names,
        properties=properties,
        required=required,
    )

    body_binding: _ParameterBinding | None = None
    body_content_type: str | None = None
    if body_info is not None:
        body_schema, body_content_type, body_required = body_info
        body_arg_name = "body" if "body" not in properties else _allocate_arg_name("body", "request", used_names)
        properties[body_arg_name] = body_schema
        if body_required:
            required.append(body_arg_name)
        body_binding = _ParameterBinding(
            arg_name=body_arg_name,
            wire_name=body_arg_name,
            location="body",
            required=body_required,
        )

    input_schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        input_schema["required"] = required

    raw_summary = operation.get("summary")
    title = raw_summary.strip() if isinstance(raw_summary, str) and raw_summary.strip() else None
    raw_description = operation.get("description")
    if isinstance(raw_description, str) and raw_description.strip():
        description = raw_description.strip()
    elif title is not None:
        description = title
    else:
        description = f"{method} {path_template}"

    openapi_meta: dict[str, Any] = {"method": method, "path": path_template}
    if api_version is not None:
        openapi_meta["version"] = api_version
    descriptor = ToolDescriptor(
        name=tool_name,
        description=description,
        input_schema=input_schema,
        annotations=_infer_method_annotations(method),
        title=title,
        meta={"openapi": openapi_meta},
        version=None,
        tags=op_tags,
        source_provider=provider_name,
        original_name=tool_name,
    )
    return _OperationBinding(
        descriptor=descriptor,
        method=method,
        path_template=path_template,
        path_params=path_bindings,
        query_params=query_bindings,
        header_params=header_bindings,
        body_param=body_binding,
        body_content_type=body_content_type,
    )


def _compile_operations(
    document: "Mapping[str, Any]",
    config: "OpenAPIImportConfig",
    provider_name: "str",
) -> "tuple[_OperationBinding, ...]":
    """Compile all permitted OpenAPI operations in `document` into tool bindings."""
    allowed_methods = {m.strip().upper() for m in config.include_methods if m.strip()} & _KNOWN_HTTP_METHODS
    raw_info = document.get("info")
    raw_api_version = raw_info.get("version") if isinstance(raw_info, Mapping) else None
    api_version = raw_api_version.strip() if isinstance(raw_api_version, str) and raw_api_version.strip() else None

    budget = _RefBudget(config.max_ref_resolutions)
    seen_names: set[str] = set()
    bindings: list[_OperationBinding] = []

    paths = document["paths"]
    for path_template, raw_path_item in paths.items():
        if not isinstance(path_template, str) or not isinstance(raw_path_item, Mapping):
            continue
        path_item = _resolve_shallow_path_item(
            raw_path_item,
            document,
            max_depth=config.max_ref_depth,
            budget=budget,
        )
        resolved_path_params: list[dict[str, Any]] | None = None
        for raw_method, raw_operation in path_item.items():
            if not isinstance(raw_method, str) or not isinstance(raw_operation, Mapping):
                continue
            method = raw_method.upper()
            if method not in allowed_methods:
                continue
            raw_tags = raw_operation.get("tags")
            op_tags = (
                tuple(tag for tag in raw_tags if isinstance(tag, str) and tag) if isinstance(raw_tags, list) else ()
            )
            base_name = _derive_base_operation_name(method, path_template, raw_operation)
            if not _should_include_operation(base_name, op_tags, config):
                continue
            tool_name = _deduplicate_name(base_name, seen_names)
            if resolved_path_params is None:
                resolved_path_params = _resolve_parameter_list(
                    path_item.get("parameters"),
                    document,
                    max_depth=config.max_ref_depth,
                    budget=budget,
                )
            bindings.append(
                _compile_operation(
                    method=method,
                    path_template=path_template,
                    resolved_path_params=resolved_path_params,
                    operation=raw_operation,
                    document=document,
                    tool_name=tool_name,
                    op_tags=op_tags,
                    api_version=api_version,
                    provider_name=provider_name,
                    max_depth=config.max_ref_depth,
                    budget=budget,
                )
            )
    return tuple(bindings)


def _format_scalar_value(value: "Any") -> "str":
    """Convert an argument scalar or mapping value to an HTTP parameter string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Mapping):
        return encode_json(dict(value)).decode("utf-8")
    return str(value)


def _encode_path_segment(value: "Any") -> "str":
    """Percent-encode a path parameter value so `/` and `..` cannot traverse API paths."""
    raw_value = _format_scalar_value(value)
    encoded = urllib.parse.quote(raw_value, safe="")
    if raw_value in {".", ".."} or ".." in raw_value or "/" in raw_value or "\\" in raw_value:
        encoded = encoded.replace(".", "%2E")
    return encoded


def _join_base_url(base_url: "str", rendered_path: "str") -> "str":
    """Join `base_url` and `rendered_path` while preserving and enforcing `base_url` path prefix."""
    joined = base_url if not rendered_path else f"{base_url.rstrip('/')}/{rendered_path.lstrip('/')}"
    base_parts = urllib.parse.urlsplit(base_url)
    joined_parts = urllib.parse.urlsplit(joined)
    if (
        joined_parts.scheme != base_parts.scheme
        or joined_parts.netloc != base_parts.netloc
        or joined_parts.query
        or joined_parts.fragment
        or any(seg in {".", ".."} for seg in joined_parts.path.split("/"))
    ):
        msg = f"Joined OpenAPI URL escaped base_url authority or path: {joined!r}"
        raise ValueError(msg)
    base_prefix = posixpath.normpath(base_parts.path).rstrip("/") if base_parts.path else ""
    joined_norm = posixpath.normpath(joined_parts.path) if joined_parts.path else ""
    if base_prefix and base_prefix not in {"/", joined_norm} and not joined_norm.startswith(f"{base_prefix}/"):
        msg = f"Joined OpenAPI URL escaped base_url path prefix {base_prefix!r}: {joined_parts.path!r}"
        raise ValueError(msg)
    return joined


def _is_non_network_client(client: "httpx2.AsyncClient | None") -> "bool":
    """Return `True` only when `client` uses an explicit non-network ASGI or mock transport."""
    if client is None:
        return False
    transport = getattr(client, "_transport", None)
    return isinstance(transport, (httpx2.ASGITransport, httpx2.MockTransport)) and not getattr(client, "_mounts", None)


def _render_operation_path(
    binding: "_OperationBinding",
    arguments: "Mapping[str, Any]",
) -> "str":
    """Substitute percent-encoded path parameter values into `binding.path_template`."""
    encoded_values: dict[str, str] = {}
    for param in binding.path_params:
        if param.arg_name not in arguments or arguments[param.arg_name] is None:
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message=f"Missing required path parameter: {param.arg_name}")
            )
        encoded_values[param.wire_name] = _encode_path_segment(arguments[param.arg_name])
    return _TEMPLATE_VAR_RE.sub(lambda match: encoded_values[match.group(1)], binding.path_template)


def _build_query_params(
    query_params: "tuple[_ParameterBinding, ...]",
    arguments: "Mapping[str, Any]",
) -> "tuple[tuple[str, str], ...]":
    """Build ordered outbound query `(name, value)` pairs from tool arguments."""
    pairs: list[tuple[str, str]] = []
    for param in query_params:
        if param.arg_name not in arguments or arguments[param.arg_name] is None:
            if param.required:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Missing required query parameter: {param.arg_name}")
                )
            continue
        raw_value = arguments[param.arg_name]
        if isinstance(raw_value, (list, tuple)):
            pairs.extend((param.wire_name, _format_scalar_value(item)) for item in raw_value)
        else:
            pairs.append((param.wire_name, _format_scalar_value(raw_value)))
    return tuple(pairs)


def _build_request_headers(
    static_headers: "Mapping[str, str]",
    header_params: "tuple[_ParameterBinding, ...]",
    arguments: "Mapping[str, Any]",
) -> "dict[str, str]":
    """Build outbound HTTP headers combining static config headers and operation header params."""
    headers: dict[str, str] = {}
    lower_to_key: dict[str, str] = {}
    for raw_name, raw_val in static_headers.items():
        lowered = raw_name.strip().lower()
        if lowered in _FORBIDDEN_HEADERS:
            continue
        existing = lower_to_key.get(lowered)
        if existing is not None:
            del headers[existing]
        headers[raw_name] = raw_val
        lower_to_key[lowered] = raw_name

    for param in header_params:
        if param.arg_name not in arguments or arguments[param.arg_name] is None:
            if param.required:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Missing required header parameter: {param.arg_name}")
                )
            continue
        lowered = param.wire_name.strip().lower()
        if lowered in _FORBIDDEN_HEADERS:
            continue
        raw_value = arguments[param.arg_name]
        rendered = (
            ",".join(_format_scalar_value(item) for item in raw_value)
            if isinstance(raw_value, (list, tuple))
            else _format_scalar_value(raw_value)
        )
        try:
            _validate_header_pair(param.wire_name, rendered)
        except ValueError as exc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
        existing = lower_to_key.get(lowered)
        if existing is not None:
            del headers[existing]
        headers[param.wire_name] = rendered
        lower_to_key[lowered] = param.wire_name
    return headers


def _encode_request_body(
    binding: "_OperationBinding",
    arguments: "Mapping[str, Any]",
    headers: "dict[str, str]",
) -> "bytes | None":
    """Serialize an operation's JSON request body and ensure `Content-Type` is set."""
    body_param = binding.body_param
    if body_param is None:
        return None
    if body_param.arg_name not in arguments:
        if body_param.required:
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message=f"Missing required body parameter: {body_param.arg_name}")
            )
        return None
    raw_body = arguments[body_param.arg_name]
    if raw_body is None and not body_param.required:
        return None
    if not any(key.lower() == "content-type" for key in headers):
        headers["Content-Type"] = binding.body_content_type or "application/json"
    return encode_json(raw_body)


def _is_json_media_type(content_type: "str") -> "bool":
    """Return `True` if `content_type` indicates `application/json` or a `*+json` subtype."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _build_success_call_result(content_type: "str", body_bytes: "bytes") -> "dict[str, Any]":
    """Map a `2xx` HTTP response body into an MCP `CallToolResult` dict."""
    if not body_bytes:
        return {"content": [{"type": "text", "text": ""}], "isError": False}
    if _is_json_media_type(content_type):
        try:
            decoded = decode_json(body_bytes)
        except (SerializationException, msgspec.DecodeError, ValueError):
            return {
                "content": [{"type": "text", "text": body_bytes.decode("utf-8", errors="replace")}],
                "isError": False,
            }
        rendered_json = encode_json(decoded).decode("utf-8")
        result: dict[str, Any] = {
            "content": [{"type": "text", "text": rendered_json}],
            "isError": False,
        }
        if isinstance(decoded, dict):
            result["structuredContent"] = decoded
        return result
    return {
        "content": [{"type": "text", "text": body_bytes.decode("utf-8", errors="replace")}],
        "isError": False,
    }


def _build_http_call_result(status_code: "int", content_type: "str", body_bytes: "bytes") -> "dict[str, Any]":
    """Map an HTTP response status code and body bytes into an MCP `CallToolResult` dict."""
    if _HTTP_REDIRECT_MIN <= status_code < _HTTP_ERROR_MIN:
        return {
            "content": [{"type": "text", "text": f"HTTP {status_code} redirect response is not followed"}],
            "isError": True,
        }
    if status_code >= _HTTP_ERROR_MIN:
        body_text = body_bytes.decode("utf-8", errors="replace").strip()
        message = f"HTTP {status_code}: {body_text}" if body_text else f"HTTP {status_code}"
        return {
            "content": [{"type": "text", "text": message}],
            "isError": True,
        }
    if status_code < _HTTP_SUCCESS_MIN:
        return {
            "content": [{"type": "text", "text": f"Unexpected HTTP status {status_code}"}],
            "isError": True,
        }
    return _build_success_call_result(content_type, body_bytes)


def _parse_content_length(header_value: "str | None") -> "int | None":
    """Parse a non-negative integer `Content-Length` header value, or return `None`."""
    if not header_value:
        return None
    cleaned = header_value.strip()
    if not cleaned.isdigit():
        return None
    return int(cleaned)


class OpenAPIProvider:
    """`Provider` exposing OpenAPI 3.x operations as MCP tools backed by `httpx2.AsyncClient`."""

    __slots__ = (
        "_base_url",
        "_config",
        "_custom_client",
        "_descriptors",
        "_name",
        "_operations",
        "_owned_client",
        "_static_headers",
    )

    def __init__(
        self,
        *,
        name: "str",
        base_url: "str",
        operations: "Sequence[_OperationBinding]",
        config: "OpenAPIImportConfig",
        client: "httpx2.AsyncClient | None" = None,
    ) -> "None":
        """Initialize `OpenAPIProvider` with compiled operations and HTTP execution settings."""
        self._name = name
        self._base_url = base_url
        self._config = config
        self._custom_client: httpx2.AsyncClient | None = client
        self._owned_client: httpx2.AsyncClient | None = None
        self._static_headers: dict[str, str] = dict(config.headers)
        for header_name, header_value in self._static_headers.items():
            _validate_header_pair(header_name, header_value)
        self._operations: dict[str, _OperationBinding] = {binding.descriptor.name: binding for binding in operations}
        self._descriptors: tuple[ToolDescriptor, ...] = tuple(binding.descriptor for binding in operations)

    @property
    def name(self) -> "str":
        """Logical identifier of this OpenAPI provider."""
        return self._name

    @property
    def base_url(self) -> "str":
        """Validated base URL for outbound API requests."""
        return self._base_url

    @property
    def config(self) -> "OpenAPIImportConfig":
        """Active `OpenAPIImportConfig` governing tool execution."""
        return self._config

    def _get_client(self) -> "httpx2.AsyncClient":
        """Return the injected `httpx2.AsyncClient` or lazily create an owned client."""
        if self._custom_client is not None:
            return self._custom_client
        if self._owned_client is None:

            async def _strip_owned_cookie(request: "httpx2.Request") -> "None":
                if "cookie" in request.headers:
                    del request.headers["cookie"]

            async def _clear_owned_cookies(_response: "httpx2.Response") -> "None":
                if self._owned_client is not None:
                    self._owned_client.cookies.clear()

            created: httpx2.AsyncClient = httpx2.AsyncClient(
                timeout=self._config.timeout,
                follow_redirects=False,
                event_hooks={
                    "request": [_strip_owned_cookie],
                    "response": [_clear_owned_cookies],
                },
            )
            self._owned_client = created
        return self._owned_client

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """Return tool descriptors generated from the OpenAPI specification."""
        return self._descriptors

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Invoke an OpenAPI operation over `httpx2.AsyncClient` and map the response to MCP."""
        binding = self._operations.get(name)
        if binding is None or (version is not None and binding.descriptor.version != version):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        if not isinstance(arguments, Mapping):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Tool arguments must be a mapping"))

        rendered_path = _render_operation_path(binding, arguments)
        target_url = _join_base_url(self._base_url, rendered_path)
        validate_outbound_url(target_url, policy=self._config.url_policy)
        if not _is_non_network_client(self._custom_client):
            await resolve_and_validate_url(target_url, policy=self._config.url_policy)

        query_params = _build_query_params(binding.query_params, arguments)
        request_headers = _build_request_headers(self._static_headers, binding.header_params, arguments)
        body_content = _encode_request_body(binding, arguments, request_headers)

        return await self._send_http_request(
            binding.method,
            target_url,
            query_params=query_params,
            request_headers=request_headers,
            body_content=body_content,
        )

    async def _send_http_request(
        self,
        method: "str",
        target_url: "str",
        *,
        query_params: "tuple[tuple[str, str], ...]",
        request_headers: "dict[str, str]",
        body_content: "bytes | None",
    ) -> "dict[str, Any]":
        """Stream one outbound HTTP request enforcing `follow_redirects=False` and `max_response_bytes`."""
        http_client: httpx2.AsyncClient = self._get_client()
        max_bytes = self._config.max_response_bytes
        try:
            async with http_client.stream(
                method,
                target_url,
                params=query_params or None,
                headers=request_headers or None,
                content=body_content,
                follow_redirects=False,
                timeout=self._config.timeout,
            ) as raw_response:
                response: httpx2.Response = raw_response
                declared_length = _parse_content_length(response.headers.get("content-length"))
                if declared_length is not None and declared_length > max_bytes:
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": f"HTTP response exceeded max_response_bytes ({max_bytes} bytes)",
                            }
                        ],
                        "isError": True,
                    }
                body_buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body_buf) + len(chunk) > max_bytes:
                        return {
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"HTTP response exceeded max_response_bytes ({max_bytes} bytes)",
                                }
                            ],
                            "isError": True,
                        }
                    body_buf.extend(chunk)
                status_code = response.status_code
                content_type = response.headers.get("content-type", "")
        except httpx2.HTTPError as exc:
            return {
                "content": [{"type": "text", "text": f"HTTP request failed: {exc}"}],
                "isError": True,
            }
        return _build_http_call_result(status_code, content_type, bytes(body_buf))

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """Return an empty tuple because OpenAPI providers expose tools only."""
        return ()

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """Return an empty tuple because OpenAPI providers expose tools only."""
        return ()

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Raise `INVALID_PARAMS` because OpenAPI providers do not serve resources."""
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """Return an empty tuple because OpenAPI providers expose tools only."""
        return ()

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Raise `INVALID_PARAMS` because OpenAPI providers do not serve prompts."""
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))

    async def close(self) -> "None":
        """Close any internally created `httpx2.AsyncClient` inside a shielded cancel scope."""
        if self._owned_client is not None:
            client_to_close = self._owned_client
            self._owned_client = None
            with anyio.CancelScope(shield=True):
                await client_to_close.aclose()


def _resolve_import_config(
    *,
    config: "OpenAPIImportConfig | None",
    base_url: "str | None",
    allowed_hosts: "Sequence[str] | None",
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
    headers: "Mapping[str, str] | None",
    timeout: "float",
    include_operations: "Sequence[str] | None",
    exclude_operations: "Sequence[str] | None",
    include_tags: "Sequence[str] | None",
    exclude_tags: "Sequence[str] | None",
) -> "OpenAPIImportConfig":
    """Merge an optional `OpenAPIImportConfig` with explicit `import_openapi` keyword arguments."""
    validated_hosts = _normalize_str_sequence(allowed_hosts, param_name="allowed_hosts")
    validated_include_ops = _normalize_str_sequence(include_operations, param_name="include_operations")
    validated_exclude_ops = _normalize_str_sequence(exclude_operations, param_name="exclude_operations")
    validated_include_tags = _normalize_str_sequence(include_tags, param_name="include_tags")
    validated_exclude_tags = _normalize_str_sequence(exclude_tags, param_name="exclude_tags")

    if config is None:
        normalized_hosts = tuple(host.strip().lower() for host in (validated_hosts or ()) if host.strip())
        policy = OutboundURLPolicy(
            allowed_hosts=normalized_hosts,
            require_host_allowlist=True,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=allow_private_networks,
        )
        return OpenAPIImportConfig(
            base_url=base_url,
            url_policy=policy,
            include_operations=validated_include_ops,
            exclude_operations=validated_exclude_ops,
            include_tags=validated_include_tags,
            exclude_tags=validated_exclude_tags,
            headers=dict(headers) if headers is not None else {},
            timeout=timeout,
        )

    policy = config.url_policy
    if validated_hosts is not None or allow_insecure_http or allow_private_networks:
        normalized_hosts = (
            tuple(host.strip().lower() for host in validated_hosts if host.strip())
            if validated_hosts is not None
            else policy.allowed_hosts
        )
        policy = OutboundURLPolicy(
            allowed_hosts=normalized_hosts,
            require_host_allowlist=policy.require_host_allowlist,
            allow_insecure_http=policy.allow_insecure_http or allow_insecure_http,
            allow_private_networks=policy.allow_private_networks or allow_private_networks,
        )
    merged_headers = dict(config.headers)
    if headers is not None:
        merged_headers.update(headers)
    effective_timeout = timeout if timeout != _DEFAULT_TIMEOUT else config.timeout
    return OpenAPIImportConfig(
        base_url=base_url if base_url is not None else config.base_url,
        url_policy=policy,
        include_operations=(validated_include_ops if validated_include_ops is not None else config.include_operations),
        exclude_operations=(validated_exclude_ops if validated_exclude_ops is not None else config.exclude_operations),
        include_tags=validated_include_tags if validated_include_tags is not None else config.include_tags,
        exclude_tags=validated_exclude_tags if validated_exclude_tags is not None else config.exclude_tags,
        include_methods=config.include_methods,
        headers=merged_headers,
        timeout=effective_timeout,
        max_ref_depth=config.max_ref_depth,
        max_ref_resolutions=config.max_ref_resolutions,
        max_spec_bytes=config.max_spec_bytes,
        max_response_bytes=config.max_response_bytes,
    )


def import_openapi(
    spec: "Mapping[str, Any] | str | bytes | Path",
    *,
    name: "str | None" = None,
    client: "httpx2.AsyncClient | None" = None,
    config: "OpenAPIImportConfig | None" = None,
    base_url: "str | None" = None,
    allowed_hosts: "Sequence[str] | None" = None,
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
    headers: "Mapping[str, str] | None" = None,
    timeout: "float" = _DEFAULT_TIMEOUT,
    include_operations: "Sequence[str] | None" = None,
    exclude_operations: "Sequence[str] | None" = None,
    include_tags: "Sequence[str] | None" = None,
    exclude_tags: "Sequence[str] | None" = None,
) -> "OpenAPIProvider":
    """Import an OpenAPI 3.0 or 3.1 specification into an `OpenAPIProvider`.

    Loads and validates the specification within `max_spec_bytes`, enforces
    fail-closed SSRF checks on the resolved base URL, expands bounded local
    `#/` JSON Pointer references, and maps matching HTTP operations to MCP
    `ToolDescriptor` entries with inferred `ToolAnnotations`.

    Args:
        spec: OpenAPI 3.x mapping, raw JSON/YAML `str` or `bytes`, or local `Path`.
        name: Optional logical provider name overriding `spec['info']['title']`.
        client: Optional pre-configured `httpx2.AsyncClient` for outbound calls.
        config: Optional `OpenAPIImportConfig` supplying full import settings.
        base_url: Explicit target base URL overriding `spec['servers'][0]['url']`.
        allowed_hosts: Allowed outbound target hostnames or `host:port` strings.
        allow_insecure_http: Opt-in to allow `http://` target URLs.
        allow_private_networks: Opt-in to allow loopback and private IP targets.
        headers: Static HTTP headers sent with outbound API requests.
        timeout: Positive finite request timeout in seconds.
        include_operations: Optional allowlist of operation names to expose.
        exclude_operations: Optional denylist of operation names to omit.
        include_tags: Optional allowlist of OpenAPI tags to expose.
        exclude_tags: Optional denylist of OpenAPI tags to omit.

    Returns:
        A configured `OpenAPIProvider` ready to attach to `MCP` or `LitestarMCP`.

    Raises:
        TypeError: If `spec` is not a mapping, `str`, `bytes`, or `Path`.
        ValueError: If the spec is invalid, Swagger 2.0, too large, contains
            external `$ref` pointers, or fails outbound URL validation.
    """
    effective_config = _resolve_import_config(
        config=config,
        base_url=base_url,
        allowed_hosts=allowed_hosts,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
        headers=headers,
        timeout=timeout,
        include_operations=include_operations,
        exclude_operations=exclude_operations,
        include_tags=include_tags,
        exclude_tags=exclude_tags,
    )
    document = _load_openapi_document(spec, max_spec_bytes=effective_config.max_spec_bytes)
    _validate_openapi_document(document)
    resolved_base_url = _resolve_base_url(document, effective_config)

    if name is not None:
        cleaned_name = name.strip()
        if not cleaned_name:
            msg = "name must be a non-empty string when provided"
            raise ValueError(msg)
        provider_name = cleaned_name
    else:
        raw_info = document.get("info")
        raw_title = raw_info.get("title") if isinstance(raw_info, Mapping) else None
        provider_name = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "openapi"

    operations = _compile_operations(document, effective_config, provider_name)
    return OpenAPIProvider(
        name=provider_name,
        base_url=resolved_base_url,
        operations=operations,
        config=effective_config,
        client=client,
    )

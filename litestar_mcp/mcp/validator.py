"""Remote MCP readiness validator for schemas, tool descriptors, and OAuth 2.1 security."""

import asyncio
import copy
import inspect
import ipaddress
import math
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, TypeVar
from urllib.parse import unquote, urlsplit

import anyio
import msgspec

from litestar_mcp.core.schema_builder import cached_schema_for_handler
from litestar_mcp.mcp.registry import resolve_descriptor_fields, resolve_tool_annotations, resolve_tool_output_schema
from litestar_mcp.utils import (
    get_handler_function,
    get_mcp_metadata,
    handler_tags,
    render_description,
    should_include_handler,
    validate_tool_descriptions,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from litestar import Litestar

    from litestar_mcp.mcp.config import MCPConfig
    from litestar_mcp.mcp.plugin import LitestarMCP
    from litestar_mcp.mcp.providers import ToolDescriptor
    from litestar_mcp.mcp.registry import Registry
    from litestar_mcp.mcp.ui.a2ui import A2UIConfig, A2UIReservedToolHandler

__all__ = (
    "MAX_MCP_TOOL_NAME_LENGTH",
    "ReadinessReport",
    "ValidationIssue",
    "ValidationSeverity",
    "validate_json_schema_2020_12",
    "validate_mcp_readiness",
    "validate_oauth_readiness",
    "validate_tool_catalog",
)

MAX_MCP_TOOL_NAME_LENGTH: int = 256
"""Maximum recommended MCP tool name length in characters."""

ValidationSeverity = Literal["error", "warning"]

_VALID_JSON_SCHEMA_TYPES: frozenset[str] = frozenset({
    "object",
    "array",
    "string",
    "number",
    "integer",
    "boolean",
    "null",
})
_CORE_ANNOTATION_HINTS: tuple[str, ...] = ("readOnlyHint", "destructiveHint", "idempotentHint")
_BOOLEAN_ANNOTATION_HINTS: tuple[str, ...] = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
_SUBSCHEMA_KEYWORDS: tuple[str, ...] = (
    "additionalProperties",
    "unevaluatedProperties",
    "unevaluatedItems",
    "contains",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
)
_COMBINATOR_KEYWORDS: tuple[str, ...] = ("anyOf", "oneOf", "allOf")
_MAPPING_OF_SCHEMAS_KEYWORDS: tuple[str, ...] = (
    "properties",
    "patternProperties",
    "dependentSchemas",
    "$defs",
    "definitions",
)
_NON_NEGATIVE_INT_KEYWORDS: tuple[str, ...] = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
)
_NUMERIC_BOUND_KEYWORDS: tuple[str, ...] = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
_CONTROL_CHAR_LIMIT = 32
_ASCII_DEL = 127
_MAX_SCHEMA_DEPTH = 128
_DEFAULT_MAX_TOOL_DESCRIPTION_LENGTH = 1000
_DEFAULT_MAX_PARAM_DESCRIPTION_LENGTH = 750
_DEFAULT_MAX_OUTPUT_FIELD_DESCRIPTION_LENGTH = 300
_VIOLATION_TARGET_RE = re.compile(r"^Tool '([^']+)'")
_VIOLATION_PARAM_RE = re.compile(r"(?:parameter|output field) '([^']+)'")
_T = TypeVar("_T")
_RESERVED_A2UI_TOOL_DESCRIPTIONS: dict[str, str] = {
    "a2ui_action": "Handle an A2UI surface user action event.",
    "a2ui_error": "Handle an A2UI surface client error report.",
    "a2ui_call_function": "Handle an A2UI surface renderer function invocation.",
    "a2ui_function_response": "Handle an A2UI surface agent function response.",
}


def _active_reserved_a2ui_handlers(a2ui_cfg: "A2UIConfig | None") -> "dict[str, A2UIReservedToolHandler]":
    """Return active `A2UIConfig` reserved tool callbacks keyed by tool name."""
    if a2ui_cfg is None or a2ui_cfg.enabled is False:
        return {}
    candidates = (
        ("a2ui_action", a2ui_cfg.action_handler),
        ("a2ui_error", a2ui_cfg.error_handler),
        ("a2ui_call_function", a2ui_cfg.call_function_handler),
        ("a2ui_function_response", a2ui_cfg.function_response_handler),
    )
    return {name: handler for name, handler in candidates if handler is not None}


def _resolve_description_bounds(
    config: "MCPConfig",
    *,
    max_tool_description_length: "int | None" = None,
    max_param_description_length: "int | None" = None,
    max_output_field_description_length: "int | None" = None,
    apply_defaults: "bool" = True,
) -> "tuple[int | None, int | None, int | None]":
    """Resolve effective tool, parameter, and output-field description length bounds."""

    def _pick(override: "int | None", configured: "int | None", default: "int") -> "int | None":
        if override is not None:
            return override
        if configured is not None:
            return configured
        return default if apply_defaults else None

    return (
        _pick(max_tool_description_length, config.max_tool_description_length, _DEFAULT_MAX_TOOL_DESCRIPTION_LENGTH),
        _pick(max_param_description_length, config.max_param_description_length, _DEFAULT_MAX_PARAM_DESCRIPTION_LENGTH),
        _pick(
            max_output_field_description_length,
            config.max_output_field_description_length,
            _DEFAULT_MAX_OUTPUT_FIELD_DESCRIPTION_LENGTH,
        ),
    )


class ValidationIssue(msgspec.Struct, frozen=True, kw_only=True):
    """Single readiness finding emitted by `validate_mcp_readiness`."""

    code: str
    """Stable machine-readable diagnostic identifier (for example `"tool.name_length"`)."""
    severity: ValidationSeverity
    """Finding severity (`"error"` blocks readiness; `"warning"` blocks when `strict=True`)."""
    target: str
    """Affected tool, schema path, or configuration section."""
    message: str
    """Concise human-readable explanation of the issue."""
    remediation: str | None = None
    """Optional actionable fix guidance."""

    def to_dict(self) -> "dict[str, Any]":
        """Serialize the validation issue into a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "target": self.target,
            "message": self.message,
        }
        if self.remediation is not None:
            payload["remediation"] = self.remediation
        return payload


class ReadinessReport(msgspec.Struct, frozen=True, kw_only=True):
    """Aggregated readiness report for a Litestar MCP application."""

    ok: bool
    """True when zero blocking findings exist under the requested strictness policy."""
    tool_count: int
    """Total number of advertised MCP tools evaluated."""
    oauth_configured: bool
    """Whether `MCPConfig.oauth` is configured on the application."""
    issues: tuple[ValidationIssue, ...] = ()
    """Ordered tuple of all readiness errors and warnings."""

    @property
    def errors(self) -> "tuple[ValidationIssue, ...]":
        """Return only error-severity findings from `issues`."""
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> "tuple[ValidationIssue, ...]":
        """Return only warning-severity findings from `issues`."""
        return tuple(issue for issue in self.issues if issue.severity == "warning")

    def to_dict(self) -> "dict[str, Any]":
        """Serialize the readiness report into a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "tool_count": self.tool_count,
            "oauth_configured": self.oauth_configured,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _is_loopback_host(hostname: "str") -> "bool":
    normalized = hostname.rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _has_whitespace_or_control_chars(value: "str") -> "bool":
    return any(ch.isspace() or ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


def _is_non_bool_int(value: "object") -> "TypeGuard[int]":
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: "object") -> "TypeGuard[int | float]":
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _decode_pointer_segment(segment: "str") -> "str":
    return unquote(segment).replace("~1", "/").replace("~0", "~")


def _resolve_local_ref(ref: "str", root: "Mapping[str, Any]") -> "Mapping[str, Any] | bool | None":
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        return None
    for prefix, container_key in (("#/$defs/", "$defs"), ("#/definitions/", "definitions")):
        if ref.startswith(prefix):
            raw_name = ref[len(prefix) :]
            container = root.get(container_key)
            if isinstance(container, Mapping):
                decoded_name = _decode_pointer_segment(raw_name)
                candidate = container.get(decoded_name, container.get(raw_name))
                if isinstance(candidate, (Mapping, bool)):
                    return candidate

    current: object = root
    for segment in ref[2:].split("/"):
        token = _decode_pointer_segment(segment)
        if isinstance(current, Mapping) and token in current:
            current = current[token]
        elif isinstance(current, list) and token.isdigit():
            idx = int(token)
            if idx < 0 or idx >= len(current):
                return None
            current = current[idx]
        else:
            return None
    return current if isinstance(current, (Mapping, bool)) else None


def _resolve_root_type(schema: "Mapping[str, Any]") -> "object":
    current: Mapping[str, Any] = schema
    visited_refs: set[str] = set()
    visited_ids: set[int] = set()
    while "type" not in current:
        node_id = id(current)
        if node_id in visited_ids:
            return None
        visited_ids.add(node_id)
        ref = current.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#") or ref in visited_refs:
            return None
        visited_refs.add(ref)
        target = _resolve_local_ref(ref, schema)
        if not isinstance(target, Mapping):
            return None
        current = target
    return current.get("type")


def _validate_type_keyword(raw_type: "object", path: "str", errors: "list[str]") -> "None":
    if isinstance(raw_type, str):
        if raw_type not in _VALID_JSON_SCHEMA_TYPES:
            errors.append(f"Invalid JSON Schema type {raw_type!r} at '{path}.type'.")
        return
    if isinstance(raw_type, list):
        if not raw_type:
            errors.append(f"JSON Schema 'type' array at '{path}.type' must not be empty.")
            return
        seen_types: set[str] = set()
        for item in raw_type:
            if not isinstance(item, str) or item not in _VALID_JSON_SCHEMA_TYPES:
                errors.append(f"Invalid JSON Schema type entry {item!r} at '{path}.type'.")
                return
            if item in seen_types:
                errors.append(f"Duplicate JSON Schema type entry {item!r} at '{path}.type'.")
                return
            seen_types.add(item)
        return
    errors.append(f"JSON Schema 'type' at '{path}.type' must be a string or list of unique type strings.")


def _validate_numeric_and_length_bounds(node: "Mapping[str, Any]", path: "str", errors: "list[str]") -> "None":
    for keyword in _NON_NEGATIVE_INT_KEYWORDS:
        if keyword in node:
            val: object = node[keyword]
            if not _is_non_bool_int(val) or val < 0:
                errors.append(f"Keyword '{keyword}' at '{path}' must be a non-negative integer, got {val!r}.")

    for min_key, max_key in (("minLength", "maxLength"), ("minItems", "maxItems"), ("minProperties", "maxProperties")):
        min_val: object = node.get(min_key)
        max_val: object = node.get(max_key)
        if (
            _is_non_bool_int(min_val)
            and _is_non_bool_int(max_val)
            and min_val >= 0
            and max_val >= 0
            and min_val > max_val
        ):
            errors.append(f"Keyword '{min_key}' ({min_val}) cannot exceed '{max_key}' ({max_val}) at '{path}'.")

    for keyword in _NUMERIC_BOUND_KEYWORDS:
        if keyword in node and not _is_finite_number(node[keyword]):
            errors.append(f"Keyword '{keyword}' at '{path}' must be a finite number, got {node[keyword]!r}.")

    minimum: object = node.get("minimum")
    maximum: object = node.get("maximum")
    if _is_finite_number(minimum) and _is_finite_number(maximum) and minimum > maximum:
        errors.append(f"Keyword 'minimum' ({minimum}) cannot exceed 'maximum' ({maximum}) at '{path}'.")

    if "multipleOf" in node:
        multiple_of: object = node["multipleOf"]
        if not _is_finite_number(multiple_of) or multiple_of <= 0:
            errors.append(f"Keyword 'multipleOf' at '{path}' must be a positive finite number, got {multiple_of!r}.")


def _validate_required_and_scalars(node: "Mapping[str, Any]", path: "str", errors: "list[str]") -> "None":
    if "required" in node:
        required = node["required"]
        if not isinstance(required, list):
            errors.append(f"Keyword 'required' at '{path}' must be a list of strings, got {type(required).__name__}.")
        else:
            seen_required: set[str] = set()
            for idx, item in enumerate(required):
                if not isinstance(item, str):
                    errors.append(f"Keyword 'required[{idx}]' at '{path}' must be a string, got {type(item).__name__}.")
                elif item in seen_required:
                    errors.append(f"Duplicate entry {item!r} in 'required' at '{path}'.")
                else:
                    seen_required.add(item)

    if "enum" in node:
        enum_values = node["enum"]
        if not isinstance(enum_values, list) or not enum_values:
            errors.append(f"Keyword 'enum' at '{path}' must be a non-empty list.")

    if "uniqueItems" in node and not isinstance(node["uniqueItems"], bool):
        errors.append(f"Keyword 'uniqueItems' at '{path}' must be a boolean.")

    if "pattern" in node and not isinstance(node["pattern"], str):
        errors.append(f"Keyword 'pattern' at '{path}' must be a string.")


def _validate_schema_ref(
    node: "Mapping[str, Any]",
    *,
    root: "Mapping[str, Any]",
    path: "str",
    errors: "list[str]",
    next_active_ids: "frozenset[int]",
    active_refs: "frozenset[str]",
    validated_refs: "set[str]",
    depth: "int",
) -> "None":
    if "$ref" not in node:
        return
    ref = node["$ref"]
    if not isinstance(ref, str) or not ref.strip():
        errors.append(f"Keyword '$ref' at '{path}' must be a non-empty string.")
        return
    if ref == "#" or ref.startswith("#/"):
        target = _resolve_local_ref(ref, root)
        if target is None:
            errors.append(f"Dangling $ref '{ref}' at '{path}'.")
        elif isinstance(target, Mapping) and ref not in active_refs and ref not in validated_refs:
            validated_refs.add(ref)
            _validate_schema_node(
                target,
                root=root,
                path=ref,
                errors=errors,
                active_node_ids=next_active_ids,
                active_refs=active_refs | {ref},
                validated_refs=validated_refs,
                depth=depth + 1,
            )


def _validate_schema_mappings(
    node: "Mapping[str, Any]",
    *,
    root: "Mapping[str, Any]",
    path: "str",
    errors: "list[str]",
    next_active_ids: "frozenset[int]",
    active_refs: "frozenset[str]",
    validated_refs: "set[str]",
    depth: "int",
) -> "None":
    for mapping_key in _MAPPING_OF_SCHEMAS_KEYWORDS:
        if mapping_key not in node:
            continue
        raw_mapping = node[mapping_key]
        if not isinstance(raw_mapping, Mapping):
            errors.append(f"Keyword '{mapping_key}' at '{path}' must be a mapping, got {type(raw_mapping).__name__}.")
            continue
        for entry_key, entry_schema in raw_mapping.items():
            if not isinstance(entry_key, str):
                errors.append(f"Key {entry_key!r} in '{mapping_key}' at '{path}' must be a string.")
                continue
            if not isinstance(entry_schema, (Mapping, bool)):
                errors.append(
                    f"Schema for '{mapping_key}.{entry_key}' at '{path}' must be a mapping or boolean, "
                    f"got {type(entry_schema).__name__}."
                )
                continue
            if isinstance(entry_schema, Mapping):
                if mapping_key in ("$defs", "definitions") and path == "$":
                    def_ref = f"#/{mapping_key}/{entry_key}"
                    if def_ref in validated_refs:
                        continue
                    validated_refs.add(def_ref)
                _validate_schema_node(
                    entry_schema,
                    root=root,
                    path=f"{path}.{mapping_key}.{entry_key}",
                    errors=errors,
                    active_node_ids=next_active_ids,
                    active_refs=active_refs,
                    validated_refs=validated_refs,
                    depth=depth + 1,
                )


def _validate_schema_combinators_and_items(
    node: "Mapping[str, Any]",
    *,
    root: "Mapping[str, Any]",
    path: "str",
    errors: "list[str]",
    next_active_ids: "frozenset[int]",
    active_refs: "frozenset[str]",
    validated_refs: "set[str]",
    depth: "int",
) -> "None":
    for combinator in _COMBINATOR_KEYWORDS:
        if combinator not in node:
            continue
        branches = node[combinator]
        if not isinstance(branches, list) or not branches:
            errors.append(f"Combinator '{combinator}' at '{path}' must be a non-empty list of subschemas.")
            continue
        for idx, branch in enumerate(branches):
            if not isinstance(branch, (Mapping, bool)):
                errors.append(
                    f"Subschema '{combinator}[{idx}]' at '{path}' must be a mapping or boolean, "
                    f"got {type(branch).__name__}."
                )
                continue
            if isinstance(branch, Mapping):
                _validate_schema_node(
                    branch,
                    root=root,
                    path=f"{path}.{combinator}[{idx}]",
                    errors=errors,
                    active_node_ids=next_active_ids,
                    active_refs=active_refs,
                    validated_refs=validated_refs,
                    depth=depth + 1,
                )

    if "items" in node:
        items_schema = node["items"]
        if not isinstance(items_schema, (Mapping, bool)):
            errors.append(
                f"Keyword 'items' at '{path}' must be a mapping or boolean, got {type(items_schema).__name__}."
            )
        elif isinstance(items_schema, Mapping):
            _validate_schema_node(
                items_schema,
                root=root,
                path=f"{path}.items",
                errors=errors,
                active_node_ids=next_active_ids,
                active_refs=active_refs,
                validated_refs=validated_refs,
                depth=depth + 1,
            )

    if "prefixItems" in node:
        prefix_items = node["prefixItems"]
        if not isinstance(prefix_items, list) or not prefix_items:
            errors.append(f"Keyword 'prefixItems' at '{path}' must be a non-empty list of subschemas.")
        else:
            for idx, item_schema in enumerate(prefix_items):
                if not isinstance(item_schema, (Mapping, bool)):
                    errors.append(
                        f"Subschema 'prefixItems[{idx}]' at '{path}' must be a mapping or boolean, "
                        f"got {type(item_schema).__name__}."
                    )
                    continue
                if isinstance(item_schema, Mapping):
                    _validate_schema_node(
                        item_schema,
                        root=root,
                        path=f"{path}.prefixItems[{idx}]",
                        errors=errors,
                        active_node_ids=next_active_ids,
                        active_refs=active_refs,
                        validated_refs=validated_refs,
                        depth=depth + 1,
                    )


def _validate_schema_subschemas(
    node: "Mapping[str, Any]",
    *,
    root: "Mapping[str, Any]",
    path: "str",
    errors: "list[str]",
    next_active_ids: "frozenset[int]",
    active_refs: "frozenset[str]",
    validated_refs: "set[str]",
    depth: "int",
) -> "None":
    for subschema_key in _SUBSCHEMA_KEYWORDS:
        if subschema_key not in node:
            continue
        subschema = node[subschema_key]
        if not isinstance(subschema, (Mapping, bool)):
            errors.append(
                f"Keyword '{subschema_key}' at '{path}' must be a mapping or boolean, got {type(subschema).__name__}."
            )
        elif isinstance(subschema, Mapping):
            _validate_schema_node(
                subschema,
                root=root,
                path=f"{path}.{subschema_key}",
                errors=errors,
                active_node_ids=next_active_ids,
                active_refs=active_refs,
                validated_refs=validated_refs,
                depth=depth + 1,
            )


def _validate_schema_node(
    node: "Mapping[str, Any]",
    *,
    root: "Mapping[str, Any]",
    path: "str",
    errors: "list[str]",
    active_node_ids: "frozenset[int]",
    active_refs: "frozenset[str]",
    validated_refs: "set[str]",
    depth: "int",
) -> "None":
    if depth > _MAX_SCHEMA_DEPTH:
        errors.append(f"Schema nesting depth exceeded {_MAX_SCHEMA_DEPTH} at '{path}'.")
        return
    node_id = id(node)
    if node_id in active_node_ids:
        return
    next_active_ids = active_node_ids | {node_id}

    if "$schema" in node:
        schema_uri = node["$schema"]
        if not isinstance(schema_uri, str) or not schema_uri.strip():
            errors.append(f"Keyword '$schema' at '{path}' must be a non-empty string.")

    if "type" in node:
        _validate_type_keyword(node["type"], path, errors)

    _validate_schema_ref(
        node,
        root=root,
        path=path,
        errors=errors,
        next_active_ids=next_active_ids,
        active_refs=active_refs,
        validated_refs=validated_refs,
        depth=depth,
    )
    _validate_numeric_and_length_bounds(node, path, errors)
    _validate_required_and_scalars(node, path, errors)
    _validate_schema_mappings(
        node,
        root=root,
        path=path,
        errors=errors,
        next_active_ids=next_active_ids,
        active_refs=active_refs,
        validated_refs=validated_refs,
        depth=depth,
    )
    _validate_schema_combinators_and_items(
        node,
        root=root,
        path=path,
        errors=errors,
        next_active_ids=next_active_ids,
        active_refs=active_refs,
        validated_refs=validated_refs,
        depth=depth,
    )
    _validate_schema_subschemas(
        node,
        root=root,
        path=path,
        errors=errors,
        next_active_ids=next_active_ids,
        active_refs=active_refs,
        validated_refs=validated_refs,
        depth=depth,
    )


def validate_json_schema_2020_12(schema: "Mapping[str, Any]", *, require_object_root: "bool" = False) -> "list[str]":
    """Validate structural JSON Schema 2020-12 compliance without external dependencies.

    Args:
        schema: Candidate JSON Schema mapping to validate.
        require_object_root: When `True`, require the root schema (following local
            `#/$defs/<Name>` or `#/definitions/<Name>` `$ref` targets) to have
            `"type": "object"`.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    raw_schema: object = schema
    if not isinstance(raw_schema, Mapping):
        return [f"Schema root must be a JSON object mapping, got {type(raw_schema).__name__}."]

    errors: list[str] = []
    if require_object_root:
        root_type = _resolve_root_type(raw_schema)
        if root_type != "object":
            errors.append(f'Root schema at \'$\' must declare "type": "object", got {root_type!r}.')

    _validate_schema_node(
        raw_schema,
        root=raw_schema,
        path="$",
        errors=errors,
        active_node_ids=frozenset(),
        active_refs=frozenset(),
        validated_refs=set(),
        depth=0,
    )
    return errors


def _validate_tool_annotations(
    tool_entry: "Mapping[str, Any]", *, tool_label: "str", require_annotations: "bool", issues: "list[ValidationIssue]"
) -> "None":
    annotations = tool_entry.get("annotations")
    if annotations is None:
        issues.append(
            ValidationIssue(
                code="tool.annotations_incomplete",
                severity="error" if require_annotations else "warning",
                target=f"{tool_label}.annotations",
                message=f"Tool '{tool_label}' is missing MCP ToolAnnotations.",
                remediation="Declare readOnlyHint, destructiveHint, and idempotentHint booleans on ToolAnnotations.",
            )
        )
        return
    if not isinstance(annotations, Mapping):
        issues.append(
            ValidationIssue(
                code="tool.annotations_invalid",
                severity="error",
                target=f"{tool_label}.annotations",
                message=f"Tool '{tool_label}' annotations must be a mapping, got {type(annotations).__name__}.",
                remediation="Configure ToolAnnotations as a dictionary of boolean hint flags.",
            )
        )
        return

    for hint_key in _BOOLEAN_ANNOTATION_HINTS:
        if hint_key in annotations:
            hint_value = annotations[hint_key]
            if not isinstance(hint_value, bool):
                issues.append(
                    ValidationIssue(
                        code="tool.annotations_invalid",
                        severity="error",
                        target=f"{tool_label}.annotations.{hint_key}",
                        message=(
                            f"Tool '{tool_label}' annotation '{hint_key}' must be a boolean, "
                            f"got {type(hint_value).__name__}."
                        ),
                        remediation=f"Set '{hint_key}' to True or False.",
                    )
                )

    missing_hints = [hint for hint in _CORE_ANNOTATION_HINTS if hint not in annotations]
    if missing_hints:
        issues.append(
            ValidationIssue(
                code="tool.annotations_incomplete",
                severity="error" if require_annotations else "warning",
                target=f"{tool_label}.annotations",
                message=f"Tool '{tool_label}' annotations missing {', '.join(missing_hints)}.",
                remediation="Declare readOnlyHint, destructiveHint, and idempotentHint booleans on ToolAnnotations.",
            )
        )


def _description_issue_target(violation: "str") -> "str":
    tool_match = _VIOLATION_TARGET_RE.match(violation)
    if tool_match is None:
        return "tools"
    tool_name = tool_match.group(1)
    field_match = _VIOLATION_PARAM_RE.search(violation)
    if field_match is not None:
        return f"{tool_name}.{field_match.group(1)}"
    return tool_name


def validate_tool_catalog(
    tools: "Sequence[Mapping[str, Any]]",
    *,
    max_tool_name_length: "int" = MAX_MCP_TOOL_NAME_LENGTH,
    max_tool_description_length: "int | None" = _DEFAULT_MAX_TOOL_DESCRIPTION_LENGTH,
    max_param_description_length: "int | None" = _DEFAULT_MAX_PARAM_DESCRIPTION_LENGTH,
    max_output_field_description_length: "int | None" = _DEFAULT_MAX_OUTPUT_FIELD_DESCRIPTION_LENGTH,
    require_annotations: "bool" = False,
) -> "list[ValidationIssue]":
    """Validate an advertised MCP tool catalog for naming, schemas, annotations, and descriptions.

    Args:
        tools: Sequence of MCP tool descriptor mappings.
        max_tool_name_length: Maximum permitted character length for tool names.
        max_tool_description_length: Maximum characters allowed for tool descriptions, or `None`.
        max_param_description_length: Maximum characters allowed for input parameter descriptions, or `None`.
        max_output_field_description_length: Maximum characters allowed for output field descriptions, or `None`.
        require_annotations: Emit `"error"` instead of `"warning"` for missing or incomplete `ToolAnnotations`.

    Returns:
        Ordered list of `ValidationIssue` findings across all inspected tools.
    """
    issues: list[ValidationIssue] = []
    seen_names: set[str] = set()

    for idx, tool_entry in enumerate(tools):
        raw_name = tool_entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            issues.append(
                ValidationIssue(
                    code="tool.name_missing",
                    severity="error",
                    target=f"tools[{idx}]",
                    message=f"Tool descriptor at index {idx} is missing a non-empty string 'name'.",
                    remediation="Provide a unique non-empty 'name' string on every MCP tool.",
                )
            )
            tool_label = f"tools[{idx}]"
        else:
            tool_label = raw_name
            if len(raw_name) > max_tool_name_length:
                issues.append(
                    ValidationIssue(
                        code="tool.name_length",
                        severity="error",
                        target=raw_name,
                        message=(
                            f"Tool '{raw_name}' name length {len(raw_name)} exceeds maximum {max_tool_name_length}."
                        ),
                        remediation=f"Shorten the tool name to {max_tool_name_length} characters or fewer.",
                    )
                )
            if raw_name in seen_names:
                issues.append(
                    ValidationIssue(
                        code="tool.name_duplicate",
                        severity="error",
                        target=raw_name,
                        message=f"Duplicate MCP tool name '{raw_name}'.",
                        remediation="Ensure every advertised MCP tool exposes a unique name.",
                    )
                )
            else:
                seen_names.add(raw_name)
            if _has_whitespace_or_control_chars(raw_name):
                issues.append(
                    ValidationIssue(
                        code="tool.name_format",
                        severity="warning",
                        target=raw_name,
                        message=f"Tool name '{raw_name}' contains whitespace or control characters.",
                        remediation="Use printable non-whitespace characters in MCP tool names.",
                    )
                )

        input_schema = tool_entry.get("inputSchema")
        if not isinstance(input_schema, Mapping):
            issues.append(
                ValidationIssue(
                    code="tool.input_schema_invalid",
                    severity="error",
                    target=f"{tool_label}.inputSchema",
                    message=f"Tool '{tool_label}' inputSchema must be a JSON Schema object mapping.",
                    remediation="Provide a JSON Schema 2020-12 object schema for inputSchema.",
                )
            )
        else:
            issues.extend(
                ValidationIssue(
                    code="tool.input_schema_invalid",
                    severity="error",
                    target=f"{tool_label}.inputSchema",
                    message=schema_error,
                    remediation="Fix the tool inputSchema to conform to JSON Schema 2020-12 with root type 'object'.",
                )
                for schema_error in validate_json_schema_2020_12(input_schema, require_object_root=True)
            )

        if "outputSchema" in tool_entry:
            output_schema = tool_entry["outputSchema"]
            if not isinstance(output_schema, Mapping):
                issues.append(
                    ValidationIssue(
                        code="tool.output_schema_invalid",
                        severity="error",
                        target=f"{tool_label}.outputSchema",
                        message=f"Tool '{tool_label}' outputSchema must be a JSON Schema object mapping.",
                        remediation="Configure outputSchema as a JSON Schema 2020-12 object schema or omit it.",
                    )
                )
            else:
                issues.extend(
                    ValidationIssue(
                        code="tool.output_schema_invalid",
                        severity="error",
                        target=f"{tool_label}.outputSchema",
                        message=schema_error,
                        remediation=(
                            "Fix the tool outputSchema to conform to JSON Schema 2020-12 with root type 'object'."
                        ),
                    )
                    for schema_error in validate_json_schema_2020_12(output_schema, require_object_root=True)
                )

        _validate_tool_annotations(
            tool_entry, tool_label=tool_label, require_annotations=require_annotations, issues=issues
        )

    description_violations = validate_tool_descriptions(
        tools,
        max_tool_description_length=max_tool_description_length,
        max_param_description_length=max_param_description_length,
        max_output_field_description_length=max_output_field_description_length,
    )
    issues.extend(
        ValidationIssue(
            code="tool.description_length",
            severity="error",
            target=_description_issue_target(violation),
            message=violation,
            remediation="Shorten tool, parameter, or output field descriptions within configured bounds.",
        )
        for violation in description_violations
    )

    return issues


def _validate_https_url_issue(
    url: "str", *, code: "str", target: "str", label: "str", remediation: "str"
) -> "ValidationIssue | None":
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return None
    hostname = parsed.hostname or ""
    is_loopback = scheme == "http" and _is_loopback_host(hostname)
    return ValidationIssue(
        code=code,
        severity="warning" if is_loopback else "error",
        target=target,
        message=f"{label} URL {url!r} uses {scheme or 'unknown'} instead of https.",
        remediation=remediation,
    )


def validate_oauth_readiness(config: "MCPConfig", *, require_oauth: "bool" = False) -> "list[ValidationIssue]":
    """Validate OAuth 2.1 metadata, proxy security flags, and Host protection on `MCPConfig`.

    Args:
        config: Litestar MCP configuration instance.
        require_oauth: Emit `"error"` instead of `"warning"` when `config.oauth` is `None`.

    Returns:
        Ordered list of `ValidationIssue` findings for OAuth and host-header readiness.
    """
    issues: list[ValidationIssue] = []
    oauth = config.oauth
    if oauth is None:
        issues.append(
            ValidationIssue(
                code="oauth.not_configured",
                severity="error" if require_oauth else "warning",
                target="config.oauth",
                message="MCPConfig.oauth is not configured; remote OAuth 2.1 discovery and auth are disabled.",
                remediation="Configure MCPConfig(oauth=OAuthAuthConfig(...)) before exposing a remote MCP server.",
            )
        )
    else:
        metadata = oauth.metadata
        resource_issue = _validate_https_url_issue(
            metadata.resource,
            code="oauth.insecure_resource_url",
            target="config.oauth.metadata.resource",
            label="OAuth protected resource",
            remediation="Use an https:// URL for OAuthMetadataConfig.resource in production.",
        )
        if resource_issue is not None:
            issues.append(resource_issue)

        for idx, server_url in enumerate(metadata.authorization_servers):
            server_issue = _validate_https_url_issue(
                server_url,
                code="oauth.insecure_auth_server",
                target=f"config.oauth.metadata.authorization_servers[{idx}]",
                label="OAuth authorization server",
                remediation="Use https:// URLs for every authorization_servers entry in production.",
            )
            if server_issue is not None:
                issues.append(server_issue)

        bearer_methods = {str(method).strip().lower() for method in metadata.bearer_methods_supported}
        if "header" not in bearer_methods or "query" in bearer_methods:
            issues.append(
                ValidationIssue(
                    code="oauth.insecure_bearer_method",
                    severity="error",
                    target="config.oauth.metadata.bearer_methods_supported",
                    message=(
                        "OAuth 2.1 requires 'header' in bearer_methods_supported and prohibits 'query', "
                        f"got {list(metadata.bearer_methods_supported)!r}."
                    ),
                    remediation='Set bearer_methods_supported=("header",) on OAuthMetadataConfig.',
                )
            )

        if getattr(metadata, "allow_insecure_http", False):
            issues.append(
                ValidationIssue(
                    code="oauth.metadata_insecure_dev_flag",
                    severity="warning",
                    target="config.oauth.metadata.allow_insecure_http",
                    message="OAuthMetadataConfig has allow_insecure_http enabled.",
                    remediation="Disable allow_insecure_http on OAuthMetadataConfig in production.",
                )
            )

        verifier = getattr(oauth, "verifier", None)
        if verifier is not None:
            from litestar_mcp.mcp.auth.verifiers import StaticTokenVerifier

            if isinstance(verifier, StaticTokenVerifier):
                issues.append(
                    ValidationIssue(
                        code="oauth.static_token_verifier",
                        severity="warning",
                        target="config.oauth.verifier",
                        message=(
                            "StaticTokenVerifier is configured; static shared bearer tokens are intended for "
                            "development or CI."
                        ),
                        remediation="Use JWTVerifier, IntrospectionTokenVerifier, or TokenInfoVerifier in production.",
                    )
                )
            if (
                getattr(verifier, "allow_insecure_http", False)
                or getattr(verifier, "_allow_insecure_http", False)
                or getattr(verifier, "allow_private_networks", False)
                or getattr(verifier, "_allow_private_networks", False)
            ):
                issues.append(
                    ValidationIssue(
                        code="oauth.verifier_insecure_dev_flag",
                        severity="warning",
                        target="config.oauth.verifier",
                        message="OAuth verifier has allow_insecure_http or allow_private_networks enabled.",
                        remediation=(
                            "Disable allow_insecure_http and allow_private_networks on the token verifier in production."
                        ),
                    )
                )

        proxy = oauth.proxy
        if proxy is not None:
            if getattr(proxy, "allow_insecure_http", False) or getattr(proxy, "allow_private_networks", False):
                issues.append(
                    ValidationIssue(
                        code="oauth.proxy_insecure_dev_flag",
                        severity="warning",
                        target="config.oauth.proxy",
                        message="OAuthProxyConfig has allow_insecure_http or allow_private_networks enabled.",
                        remediation="Disable allow_insecure_http and allow_private_networks in production.",
                    )
                )
            proxy_base_url = getattr(proxy, "base_url", None)
            if isinstance(proxy_base_url, str):
                base_url_issue = _validate_https_url_issue(
                    proxy_base_url,
                    code="oauth.proxy_insecure_base_url",
                    target="config.oauth.proxy.base_url",
                    label="OAuth proxy base_url",
                    remediation="Use an https:// URL for OAuthProxyConfig.base_url in production.",
                )
                if base_url_issue is not None:
                    issues.append(base_url_issue)

    if config.allowed_hosts is None:
        issues.append(
            ValidationIssue(
                code="server.missing_allowed_hosts",
                severity="warning",
                target="config.allowed_hosts",
                message="MCPConfig.allowed_hosts is None; Host-header DNS rebinding protection is disabled.",
                remediation="Set MCPConfig.allowed_hosts to the expected deployment hostnames for remote servers.",
            )
        )

    return issues


class _LocalToolReadinessEntry(msgspec.Struct, frozen=True, kw_only=True):
    """Internal snapshot of one local tool evaluated during readiness validation."""

    name: str
    """Logical local tool name."""
    description: str
    """Rendered LLM-facing description string."""
    input_schema: dict[str, Any]
    """JSON Schema 2020-12 input schema mapping."""
    output_schema: dict[str, Any] | None = None
    """Validated JSON Schema 2020-12 output schema mapping, if valid and present."""
    annotations: dict[str, Any] | None = None
    """Resolved MCP `ToolAnnotations` hints, if non-empty."""
    title: str | None = None
    """Optional human-readable display title."""
    icons: list[dict[str, Any]] | None = None
    """Optional icon descriptor objects."""
    meta: dict[str, Any] | None = None
    """Optional MCP `_meta` mapping."""
    version: str | None = None
    """Optional primitive version identifier."""
    tags: tuple[str, ...] = ()
    """Sorted tag tuple used by visibility transforms."""
    early_issue: ValidationIssue | None = None
    """Early output-schema validation issue captured before catalog checks."""

    def to_catalog_dict(self) -> "dict[str, Any]":
        """Render this local tool entry as a `validate_tool_catalog` dict."""
        entry: dict[str, Any] = {"name": self.name, "description": self.description, "inputSchema": self.input_schema}
        if self.output_schema is not None:
            entry["outputSchema"] = self.output_schema
        if self.annotations is not None:
            entry["annotations"] = self.annotations
        return entry


def _run_sync(coro_fn: "Callable[[], Coroutine[Any, Any, _T]]") -> "_T":
    """Execute an async helper synchronously whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return anyio.run(coro_fn)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(anyio.run, coro_fn).result()


def _collect_local_tool_entries(
    resolved_plugin: "LitestarMCP", config: "MCPConfig", registry: "Registry | None"
) -> "list[_LocalToolReadinessEntry]":
    """Collect local versioned/discovered tools and configured reserved A2UI tools."""
    if registry is not None and registry.versioned_tools:
        tool_items: list[tuple[str, str | None, Any]] = [
            (name, version, handler)
            for (name, version), handler in sorted(
                registry.versioned_tools.items(), key=lambda item: (item[0][0], item[0][1] or "")
            )
        ]
    else:
        tool_items = [(name, None, handler) for name, handler in sorted(resolved_plugin.discovered_tools.items())]

    entries: list[_LocalToolReadinessEntry] = []
    discovered_names: set[str] = set()
    for name, version, handler in tool_items:
        discovered_names.add(name)
        tags_set = handler_tags(handler)
        if not should_include_handler(name, tags_set, config):
            continue
        fn = get_handler_function(handler)
        metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
        input_schema = (
            copy.deepcopy(metadata["input_schema"])
            if "input_schema" in metadata
            else cached_schema_for_handler(handler)
        )
        early_issue: ValidationIssue | None = None
        output_schema: dict[str, Any] | None = None
        try:
            output_schema = resolve_tool_output_schema(handler, metadata, config, require_object_root=True)
        except (ValueError, TypeError) as exc:
            early_issue = ValidationIssue(
                code="tool.output_schema_invalid",
                severity="error",
                target=f"{name}.outputSchema",
                message=f"Tool '{name}' output_schema is invalid: {exc}",
                remediation="Ensure output_schema resolves to a JSON Schema 2020-12 object schema.",
            )
        annotations = resolve_tool_annotations(handler, metadata, config)
        title, icons, meta = resolve_descriptor_fields(
            handler, kind="tool", opt_keys=config.opt_keys, metadata=metadata
        )
        entries.append(
            _LocalToolReadinessEntry(
                name=name,
                description=render_description(handler, fn, kind="tool", fallback_name=name, opt_keys=config.opt_keys),
                input_schema=input_schema,
                output_schema=output_schema,
                annotations=annotations or None,
                title=title,
                icons=icons,
                meta=meta,
                version=version,
                tags=tuple(sorted(tags_set)),
                early_issue=early_issue,
            )
        )

    active_reserved = _active_reserved_a2ui_handlers(config.a2ui_config)
    if active_reserved:
        from litestar_mcp.mcp.ui.a2ui import a2ui_reserved_tool_meta, a2ui_reserved_tool_schemas

        reserved_schemas = a2ui_reserved_tool_schemas()
        reserved_meta = a2ui_reserved_tool_meta()
        for name, reserved_handler in sorted(active_reserved.items()):
            if name in discovered_names or not should_include_handler(name, set(), config):
                continue
            entries.append(
                _LocalToolReadinessEntry(
                    name=name,
                    description=inspect.getdoc(reserved_handler)
                    or _RESERVED_A2UI_TOOL_DESCRIPTIONS.get(name, f"Reserved A2UI tool: {name}"),
                    input_schema=copy.deepcopy(reserved_schemas[name]),
                    meta=copy.deepcopy(reserved_meta),
                )
            )
        entries.sort(key=lambda item: (item.name, item.version or ""))

    return entries


def _resolve_composed_catalog(
    local_entries: "list[_LocalToolReadinessEntry]", registry: "Registry"
) -> "tuple[list[dict[str, Any]], list[ValidationIssue]]":
    """Collect external provider tools, apply registered transforms, and return wire dicts + issues."""
    from litestar_mcp.core.exceptions import LitestarMCPError
    from litestar_mcp.mcp.providers import ToolDescriptor

    local_descriptors: list[ToolDescriptor] = [
        ToolDescriptor(
            name=item.name,
            description=item.description,
            input_schema=item.input_schema,
            output_schema=item.output_schema,
            annotations=item.annotations,
            title=item.title,
            icons=item.icons,
            meta=item.meta,
            version=item.version,
            tags=item.tags,
            source_provider="local",
            original_name=item.name,
        )
        for item in local_entries
    ]

    async def _collect() -> "tuple[list[ToolDescriptor], list[ValidationIssue]]":
        collected: list[ToolDescriptor] = list(local_descriptors)
        seen_keys: set[tuple[str, str | None]] = {(desc.name, desc.version) for desc in collected}
        provider_issues: list[ValidationIssue] = []
        for provider in registry.providers:
            try:
                provider_descs = list(await provider.list_tools(None))
            except (OSError, RuntimeError, LitestarMCPError, ValueError) as exc:
                provider_issues.append(
                    ValidationIssue(
                        code="provider.list_failed",
                        severity="warning",
                        target=f"providers.{provider.name}",
                        message=f"Provider '{provider.name}' failed to list tools during validation: {exc}",
                        remediation="Verify provider connectivity or runtime initialization before deployment.",
                    )
                )
                continue
            for desc in provider_descs:
                key = (desc.name, desc.version)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                collected.append(desc)

        if registry.transforms:
            from litestar_mcp.mcp.transforms import apply_tool_transforms

            transformed = await apply_tool_transforms(registry.transforms, collected, None)
            return transformed, provider_issues
        return collected, provider_issues

    descriptors, provider_issues = _run_sync(_collect)
    surviving_local_keys = {(desc.original_name or desc.name, desc.version) for desc in descriptors}
    early_issues = [
        item.early_issue
        for item in local_entries
        if item.early_issue is not None
        and (not registry.transforms or (item.name, item.version) in surviving_local_keys)
    ]
    return [desc.to_mcp_dict() for desc in descriptors], [*early_issues, *provider_issues]


def validate_mcp_readiness(
    app: "Litestar",
    *,
    plugin: "LitestarMCP | None" = None,
    strict: "bool" = False,
    require_oauth: "bool" = False,
    max_tool_name_length: "int" = MAX_MCP_TOOL_NAME_LENGTH,
    max_tool_description_length: "int | None" = None,
    max_param_description_length: "int | None" = None,
    max_output_field_description_length: "int | None" = None,
    require_annotations: "bool" = False,
) -> "ReadinessReport":
    """Run full remote readiness validation across an initialized Litestar MCP application.

    Args:
        app: Litestar application configured with `LitestarMCP`.
        plugin: Optional explicit `LitestarMCP` plugin instance overriding `app.plugins.get(LitestarMCP)`.
        strict: When `True`, warnings also cause `ReadinessReport.ok` to evaluate to `False`.
        require_oauth: When `True`, missing `MCPConfig.oauth` emits an `"error"` instead of a `"warning"`.
        max_tool_name_length: Maximum allowed character length for advertised tool names.
        max_tool_description_length: Override maximum tool description length (falls back to `MCPConfig` then `1000`).
        max_param_description_length: Override maximum parameter description length (falls back to `MCPConfig` then `750`).
        max_output_field_description_length: Override maximum output field description length (falls back to `MCPConfig` then `300`).
        require_annotations: When `True`, missing or incomplete `ToolAnnotations` emit `"error"` instead of `"warning"`.

    Returns:
        Aggregated `ReadinessReport` summarizing tool count, OAuth status, and sorted findings.

    Raises:
        RuntimeError: If `plugin` is `None` and `LitestarMCP` is not registered on `app`.
    """
    from litestar_mcp.mcp.plugin import LitestarMCP

    if plugin is None:
        try:
            resolved_plugin = app.plugins.get(LitestarMCP)
        except KeyError as exc:
            msg = "LitestarMCP plugin is not registered on the Litestar application."
            raise RuntimeError(msg) from exc
    else:
        resolved_plugin = plugin

    config = resolved_plugin.config
    registry = getattr(resolved_plugin, "registry", None)
    local_entries = _collect_local_tool_entries(resolved_plugin, config, registry)
    if registry is not None and (registry.providers or registry.transforms):
        tools, early_issues = _resolve_composed_catalog(local_entries, registry)
    else:
        tools = [item.to_catalog_dict() for item in local_entries]
        early_issues = [item.early_issue for item in local_entries if item.early_issue is not None]

    resolved_max_tool_desc, resolved_max_param_desc, resolved_max_output_desc = _resolve_description_bounds(
        config,
        max_tool_description_length=max_tool_description_length,
        max_param_description_length=max_param_description_length,
        max_output_field_description_length=max_output_field_description_length,
    )

    all_issues: list[ValidationIssue] = [
        *early_issues,
        *validate_tool_catalog(
            tools,
            max_tool_name_length=max_tool_name_length,
            max_tool_description_length=resolved_max_tool_desc,
            max_param_description_length=resolved_max_param_desc,
            max_output_field_description_length=resolved_max_output_desc,
            require_annotations=require_annotations,
        ),
        *validate_oauth_readiness(config, require_oauth=require_oauth),
    ]

    ok = not all_issues if strict else not any(issue.severity == "error" for issue in all_issues)
    return ReadinessReport(
        ok=ok, tool_count=len(tools), oauth_configured=config.oauth is not None, issues=tuple(all_issues)
    )

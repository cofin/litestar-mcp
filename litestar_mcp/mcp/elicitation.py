"""Declarative form and URL elicitation markers, schema builders, and resolvers."""

import contextlib
import copy
import enum
import inspect
import secrets
import weakref
from collections.abc import Callable, Mapping
from dataclasses import FrozenInstanceError, dataclass, is_dataclass, replace
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit

import msgspec
from litestar import Request
from typing_extensions import get_type_hints, is_typeddict

from litestar_mcp._compat import DI_DEPENDENCY_BASE, HAS_PROVIDER
from litestar_mcp.core.context import MCP_REQUEST_CONTEXT_STATE_KEY
from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.content import MCPInputRequiredResult

__all__ = (
    "MISSING_REQUIRED_CLIENT_CAPABILITY",
    "Elicit",
    "ElicitationDeclinedError",
    "ElicitationParameterSpec",
    "ElicitationResponse",
    "Resolve",
    "build_elicitation_schema",
    "extract_elicitation_specs",
    "make_elicitation_dependency",
    "resolve_declarative_elicitations",
)

MISSING_REQUIRED_CLIENT_CAPABILITY: int = -32021
_DEFS_REF_PREFIX = "#/$defs/"
_MAX_FALLBACK_CACHE_SIZE = 256
_CONTROL_CHAR_LIMIT = 0x20
_ASCII_DEL = 0x7F
_RESOLVE_STATES_ENVELOPE_KEY = "__litestar_mcp_resolve_states__"
_FLAT_PRIMITIVE_TYPES = frozenset({"string", "integer", "number", "boolean"})
_SPEC_CACHE: weakref.WeakKeyDictionary[Any, tuple["ElicitationParameterSpec", ...]] = weakref.WeakKeyDictionary()
_SPEC_FALLBACK_CACHE: dict[Any, tuple["ElicitationParameterSpec", ...]] = {}


class ElicitationDeclinedError(LitestarMCPError):
    """Raised when a required declarative elicitation is declined or cancelled by the client."""

    action: "Literal['decline', 'cancel']"
    """Client action that halted the elicitation (`"decline"` or `"cancel"`)."""
    parameter: "str"
    """Python parameter name whose elicitation was declined or cancelled."""
    message: "str"
    """Human-readable failure summary."""

    def __init__(
        self,
        action: "Literal['decline', 'cancel']",
        parameter: "str",
        message: "str | None" = None,
    ) -> "None":
        self.action = action
        self.parameter = parameter
        self.message = message or f"Client {action}d elicitation for parameter {parameter!r}"
        super().__init__(self.message)


class ElicitationResponse(msgspec.Struct, frozen=True, kw_only=True):
    """Structured wrapper exposing the client's raw elicitation decision and converted payload."""

    action: "Literal['accept', 'decline', 'cancel']"
    """Client response action (`"accept"`, `"decline"`, or `"cancel"`)."""
    content: "dict[str, Any] | None" = None
    """Raw form response mapping supplied by the client, or `None`."""
    data: "Any" = None
    """Converted domain object or unwrapped scalar value when accepted, or `None`."""

    @property
    def accepted(self) -> "bool":
        """Return whether the client accepted the elicitation challenge."""
        return self.action == "accept"


def _validate_elicitation_url(url: "str") -> "str":
    """Validate that an elicitation URL uses HTTP(S), has a host, and contains no whitespace or control chars."""
    if (
        not isinstance(url, str)
        or not url
        or any(ch.isspace() or ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in url)
    ):
        msg = "Elicit URL must be a non-empty http(s) URL without whitespace or control characters"
        raise ValueError(msg)
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        msg = f"Elicit URL must use the http or https scheme with a host, got {url!r}"
        raise ValueError(msg)
    return url


if TYPE_CHECKING:

    class _ElicitationMarkerBase:
        __slots__ = ()
else:
    _ElicitationMarkerBase = DI_DEPENDENCY_BASE


class Elicit(_ElicitationMarkerBase):
    """Declarative `Annotated` marker requesting MCP form or URL elicitation before tool execution."""

    __slots__ = (
        "elicitation_id",
        "message",
        "mode",
        "request_key",
        "requested_schema",
        "required_on_decline",
        "url",
    )

    __mcp_elicitation_marker__: ClassVar[bool] = True

    message: "str"
    """Human-readable prompt shown to the user by the MCP client."""
    mode: "Literal['form', 'url']"
    """MCP elicitation mode (`"form"` or `"url"`)."""
    url: "str | Callable[..., Any] | None"
    """Target HTTP(S) URL or sync/async builder callable when `mode == "url"`."""
    elicitation_id: "str | None"
    """Optional caller-supplied `elicitationId` for URL-mode challenges."""
    request_key: "str | None"
    """Optional override key inside `inputRequests` and `inputResponses`."""
    requested_schema: "dict[str, Any] | None"
    """Optional explicit JSON Schema object overriding schema synthesis in `"form"` mode."""
    required_on_decline: "bool"
    """When `True`, raise `ElicitationDeclinedError` on decline or cancel even for nullable types."""

    def __init__(
        self,
        message: "str",
        mode: "Literal['form', 'url']" = "form",
        url: "str | Callable[..., Any] | None" = None,
        elicitation_id: "str | None" = None,
        request_key: "str | None" = None,
        requested_schema: "dict[str, Any] | None" = None,
        required_on_decline: "bool" = False,
    ) -> "None":
        if HAS_PROVIDER:
            super().__init__(key=None, kind="named")  # type: ignore[call-arg]
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "elicitation_id", elicitation_id)
        object.__setattr__(self, "request_key", request_key)
        object.__setattr__(self, "requested_schema", requested_schema)
        object.__setattr__(self, "required_on_decline", required_on_decline)
        self._validate()

    def _validate(self) -> "None":
        if not isinstance(self.message, str) or not self.message.strip():
            msg = "Elicit message must be a non-empty string"
            raise ValueError(msg)
        if self.mode not in ("form", "url"):
            msg = f"Unsupported Elicit mode {self.mode!r}; expected 'form' or 'url'"  # type: ignore[unreachable]
            raise ValueError(msg)
        if self.request_key is not None and (not isinstance(self.request_key, str) or not self.request_key.strip()):
            msg = "Elicit request_key must be a non-empty string"
            raise ValueError(msg)
        if self.elicitation_id is not None and (
            not isinstance(self.elicitation_id, str) or not self.elicitation_id.strip()
        ):
            msg = "Elicit elicitation_id must be a non-empty string"
            raise ValueError(msg)
        if self.mode == "url":
            if self.requested_schema is not None:
                msg = "Elicit(mode='url') cannot specify requested_schema"
                raise ValueError(msg)
            if callable(self.url):
                return
            if not isinstance(self.url, str):
                msg = "Elicit(mode='url') requires an http(s) URL string or callable"
                raise ValueError(msg)
            _validate_elicitation_url(self.url)
            return
        if self.url is not None:
            msg = "Elicit(mode='form') cannot specify url"
            raise ValueError(msg)
        if self.requested_schema is not None and (
            not isinstance(self.requested_schema, Mapping) or self.requested_schema.get("type") != "object"
        ):
            msg = "Elicit requested_schema must be a mapping with type 'object'"
            raise ValueError(msg)

    def _fields_tuple(self) -> "tuple[Any, ...]":
        return (
            self.message,
            self.mode,
            self.url,
            self.elicitation_id,
            self.request_key,
            self.requested_schema,
            self.required_on_decline,
        )

    def __setattr__(self, name: "str", value: "Any") -> "None":
        msg = f"cannot assign to field {name!r}"
        raise FrozenInstanceError(msg)

    def __delattr__(self, name: "str") -> "None":
        msg = f"cannot delete field {name!r}"
        raise FrozenInstanceError(msg)

    def __eq__(self, other: "object") -> "bool":
        if type(other) is not type(self):
            return NotImplemented
        return self._fields_tuple() == other._fields_tuple()

    def __hash__(self) -> "int":
        return hash(self._fields_tuple())

    def __repr__(self) -> "str":
        return (
            f"{type(self).__name__}(message={self.message!r}, mode={self.mode!r}, url={self.url!r}, "
            f"elicitation_id={self.elicitation_id!r}, request_key={self.request_key!r}, "
            f"requested_schema={self.requested_schema!r}, required_on_decline={self.required_on_decline!r})"
        )

    def __reduce__(self) -> "tuple[Any, ...]":
        return (type(self), self._fields_tuple())


class Resolve(_ElicitationMarkerBase):
    """Declarative `Annotated` marker delegating parameter resolution to a custom sync/async callable."""

    __slots__ = ("mode", "request_key", "resolver")

    __mcp_elicitation_marker__: ClassVar[bool] = True

    resolver: "Callable[..., Any]"
    """Sync or async callable returning either `MCPInputRequiredResult` or the resolved value."""
    request_key: "str | None"
    """Optional override key used when tracking multi-round resolver state."""
    mode: "Literal['form', 'url'] | None"
    """Optional client elicitation capability mode checked before invoking `resolver`."""

    def __init__(
        self,
        resolver: "Callable[..., Any]",
        request_key: "str | None" = None,
        mode: "Literal['form', 'url'] | None" = None,
    ) -> "None":
        if HAS_PROVIDER:
            super().__init__(key=None, kind="named")  # type: ignore[call-arg]
        object.__setattr__(self, "resolver", resolver)
        object.__setattr__(self, "request_key", request_key)
        object.__setattr__(self, "mode", mode)
        self._validate()

    def _validate(self) -> "None":
        resolver: Any = self.resolver
        if not callable(resolver):
            msg = "Resolve resolver must be callable"
            raise TypeError(msg)
        if self.mode not in (None, "form", "url"):
            msg = f"Unsupported Resolve mode {self.mode!r}; expected None, 'form', or 'url'"  # type: ignore[unreachable]
            raise ValueError(msg)
        if self.request_key is not None and (not isinstance(self.request_key, str) or not self.request_key.strip()):
            msg = "Resolve request_key must be a non-empty string"
            raise ValueError(msg)

    def _fields_tuple(self) -> "tuple[Any, ...]":
        return (self.resolver, self.request_key, self.mode)

    def __setattr__(self, name: "str", value: "Any") -> "None":
        msg = f"cannot assign to field {name!r}"
        raise FrozenInstanceError(msg)

    def __delattr__(self, name: "str") -> "None":
        msg = f"cannot delete field {name!r}"
        raise FrozenInstanceError(msg)

    def __eq__(self, other: "object") -> "bool":
        if type(other) is not type(self):
            return NotImplemented
        return self._fields_tuple() == other._fields_tuple()

    def __hash__(self) -> "int":
        return hash(self._fields_tuple())

    def __repr__(self) -> "str":
        return (
            f"{type(self).__name__}(resolver={self.resolver!r}, request_key={self.request_key!r}, mode={self.mode!r})"
        )

    def __reduce__(self) -> "tuple[Any, ...]":
        return (type(self), self._fields_tuple())


@dataclass(frozen=True, slots=True)
class ElicitationParameterSpec:
    """Normalized metadata describing one `Elicit`- or `Resolve`-annotated handler parameter."""

    python_name: "str"
    """Declared Python parameter name on the target callable."""
    request_key: "str"
    """Input request identifier used inside `inputRequests` and `inputResponses`."""
    annotation: "Any"
    """Original parameter annotation preserving `Annotated` and union metadata."""
    inner_type: "Any"
    """Unwrapped domain type (or `ElicitationResponse`) extracted from the annotation."""
    nullable: "bool"
    """Whether the parameter annotation accepts `None`."""
    expects_response_wrapper: "bool"
    """Whether `inner_type` is `ElicitationResponse`."""
    default: "Any"
    """Default value declared on the Python parameter, or `inspect.Parameter.empty`."""
    marker: "Elicit | Resolve"
    """Declarative `Elicit` or `Resolve` marker attached to the parameter."""


def _is_elicitation_marker(value: "Any") -> "bool":
    """Return whether `value` is a declarative `Elicit` or `Resolve` marker."""
    return isinstance(value, (Elicit, Resolve)) or getattr(value, "__mcp_elicitation_marker__", False) is True


def _unwrap_elicitation_annotation(
    annotation: "Any",
) -> "tuple[Any, bool, Elicit | Resolve | None, list[Any]]":
    """Unwrap nested `Annotated` and `T | None` layers to expose inner type, nullability, and marker."""
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        if not args:
            return annotation, False, None, []
        inner, nullable, marker, inner_metas = _unwrap_elicitation_annotation(args[0])
        outer_metas: list[Any] = []
        for meta in args[1:]:
            if isinstance(meta, (Elicit, Resolve)):
                marker = meta
            elif not _is_elicitation_marker(meta):
                outer_metas.append(meta)
        return inner, nullable, marker, [*inner_metas, *outer_metas]
    if origin in (Union, UnionType):
        args = get_args(annotation)
        has_none = any(arg is type(None) for arg in args)
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1:
            inner, inner_nullable, marker, metas = _unwrap_elicitation_annotation(non_none[0])
            return inner, has_none or inner_nullable, marker, metas
        return annotation, has_none, None, []
    return annotation, False, None, []


def _is_scalar_elicitation_type(tp: "Any") -> "bool":
    """Return whether `tp` is a supported scalar primitive, `Literal`, or `Enum`."""
    if tp in (str, int, float, bool):
        return True
    if get_origin(tp) is Literal:
        return True
    return isinstance(tp, type) and issubclass(tp, enum.Enum)


def _infer_enum_type(values: "list[Any]") -> "str | None":
    """Infer a JSON Schema primitive `type` for an `enum` keyword when omitted by `msgspec`."""
    if not values:
        return None
    kinds = {type(item) for item in values}
    if kinds == {str}:
        return "string"
    if kinds == {bool}:
        return "boolean"
    if kinds == {int}:
        return "integer"
    if kinds <= {int, float} and bool not in kinds:
        return "number"
    return None


def _inline_local_refs(
    node: "Any",
    defs: "Mapping[str, Any]",
    active_refs: "frozenset[str]" = frozenset(),
) -> "Any":
    """Recursively expand `#/$defs/<Name>` pointers into flat inline JSON Schema nodes."""
    if isinstance(node, list):
        return [_inline_local_refs(item, defs, active_refs) for item in node]
    if not isinstance(node, Mapping):
        return node
    working: dict[str, Any] = copy.deepcopy(dict(node))
    ref = working.pop("$ref", None)
    if isinstance(ref, str) and ref.startswith(_DEFS_REF_PREFIX):
        if ref in active_refs:
            msg = "MCP form elicitation does not support recursive schemas"
            raise ValueError(msg)
        def_name = ref[len(_DEFS_REF_PREFIX) :]
        target = defs.get(def_name)
        if not isinstance(target, Mapping):
            msg = f"Unresolved schema reference {ref!r} in elicitation schema"
            raise ValueError(msg)
        resolved_target = _inline_local_refs(target, defs, active_refs | {ref})
        if not isinstance(resolved_target, dict):
            msg = f"Invalid schema definition for {ref!r}"
            raise ValueError(msg)
        merged = copy.deepcopy(resolved_target)
        for key, value in working.items():
            merged[key] = _inline_local_refs(value, defs, active_refs | {ref})
        working = merged
    else:
        for key, value in list(working.items()):
            working[key] = _inline_local_refs(value, defs, active_refs)
    enum_values = working.get("enum")
    if isinstance(enum_values, list) and "type" not in working:
        inferred = _infer_enum_type(enum_values)
        if inferred is not None:
            working["type"] = inferred
    return working


def _is_string_enum_items(items: "Any") -> "bool":
    """Return whether an array `items` schema describes string enum choices."""
    if not isinstance(items, Mapping):
        return False
    enum_values = items.get("enum")
    if isinstance(enum_values, list) and enum_values and all(isinstance(item, str) for item in enum_values):
        item_type = items.get("type")
        return item_type in (None, "string")
    for combinator in ("anyOf", "oneOf"):
        branches = items.get(combinator)
        if (
            isinstance(branches, list)
            and branches
            and all(
                isinstance(branch, Mapping)
                and isinstance(branch.get("const"), str)
                and branch.get("type") in (None, "string")
                for branch in branches
            )
        ):
            return True
    return False


def _validate_flat_property_schema(prop_schema: "Any", *, prop_name: "str") -> "None":
    """Validate that one property schema is flat (primitive, nullable primitive, or string-enum array)."""
    if not isinstance(prop_schema, Mapping):
        msg = f"MCP form elicitation property {prop_name!r} must be a JSON Schema object"
        raise TypeError(msg)
    for combinator in ("anyOf", "oneOf"):
        branches = prop_schema.get(combinator)
        if isinstance(branches, list):
            non_null = [
                branch for branch in branches if not (isinstance(branch, Mapping) and branch.get("type") == "null")
            ]
            if not non_null:
                msg = f"MCP form elicitation property {prop_name!r} cannot be strictly null"
                raise ValueError(msg)
            for branch in non_null:
                _validate_flat_property_schema(branch, prop_name=prop_name)
            return
    prop_type = prop_schema.get("type")
    if isinstance(prop_type, list):
        non_null_types = [item for item in prop_type if item != "null"]
        if not non_null_types:
            msg = f"MCP form elicitation property {prop_name!r} cannot be strictly null"
            raise ValueError(msg)
        for member_type in non_null_types:
            synthetic = dict(prop_schema)
            synthetic["type"] = member_type
            _validate_flat_property_schema(synthetic, prop_name=prop_name)
        return
    if prop_type is None and isinstance(prop_schema.get("enum"), list):
        prop_type = _infer_enum_type(prop_schema["enum"])
    if prop_type == "object":
        msg = (
            f"MCP form elicitation requires flat primitive properties; property {prop_name!r} cannot be a nested object"
        )
        raise ValueError(msg)
    if prop_type in _FLAT_PRIMITIVE_TYPES:
        return
    if prop_type == "array":
        if _is_string_enum_items(prop_schema.get("items")):
            return
        msg = (
            f"MCP form elicitation requires flat primitive properties or string-enum arrays; "
            f"property {prop_name!r} has unsupported array items"
        )
        raise ValueError(msg)
    msg = (
        f"MCP form elicitation requires flat primitive properties; "
        f"property {prop_name!r} has unsupported type {prop_type!r}"
    )
    raise ValueError(msg)


def _normalize_and_validate_flat_schema(schema: "dict[str, Any]") -> "dict[str, Any]":
    """Inline `$defs` and validate that every property in `schema` is flat."""
    result = copy.deepcopy(schema)
    raw_defs = result.pop("$defs", None)
    defs: dict[str, Any] = dict(raw_defs) if isinstance(raw_defs, Mapping) else {}
    properties = result.get("properties")
    if isinstance(properties, Mapping):
        inlined_props: dict[str, Any] = {}
        for prop_name, prop_schema in properties.items():
            resolved = _inline_local_refs(prop_schema, defs)
            _validate_flat_property_schema(resolved, prop_name=str(prop_name))
            inlined_props[str(prop_name)] = resolved
        result["properties"] = inlined_props
    return result


def build_elicitation_schema(
    annotation: "Any",
    *,
    param_name: "str",
    explicit_schema: "Mapping[str, Any] | None" = None,
) -> "tuple[dict[str, Any], bool]":
    """Build a flat MCP form `requestedSchema` for `annotation`.

    Imports schema generation helpers locally so `litestar_mcp.mcp.elicitation`
    stays free of circular imports with `litestar_mcp.utils` and `litestar_mcp.mcp.config`.

    Args:
        annotation: Parameter type annotation (`msgspec.Struct`, `dataclass`, `TypedDict`,
            scalar primitive, `Literal`, `Enum`, or `Annotated`/`T | None` wrapper).
        param_name: Python parameter name used when wrapping scalar primitives into a single-field object.
        explicit_schema: Optional explicit object JSON Schema supplied on `Elicit.requested_schema`.

    Returns:
        Tuple of ``(requested_schema, unwrap_single_field)``.

    Raises:
        ValueError: If `annotation` or `explicit_schema` cannot produce a flat MCP object schema.
    """
    from litestar_mcp.core.schema_builder import type_to_json_schema, unwrap_root_object_schema
    from litestar_mcp.core.typing import is_dataclass, is_msgspec_struct, is_schema_model

    inner_type, nullable, _, extra_metas = _unwrap_elicitation_annotation(annotation)

    if explicit_schema is not None:
        if not isinstance(explicit_schema, Mapping) or explicit_schema.get("type") != "object":
            msg = "Elicit explicit_schema must be a mapping with type 'object'"
            raise ValueError(msg)
        schema_copy = _normalize_and_validate_flat_schema(dict(explicit_schema))
        props = schema_copy.get("properties")
        unwrap = _is_scalar_elicitation_type(inner_type) and isinstance(props, Mapping) and param_name in props
        return schema_copy, unwrap

    if inner_type is ElicitationResponse or inner_type is dict or get_origin(inner_type) is dict:
        return {"type": "object", "properties": {}}, False

    if _is_scalar_elicitation_type(inner_type):
        scalar_ann: Any = inner_type
        for meta in extra_metas:
            scalar_ann = Annotated[scalar_ann, meta]
        prop_schema = copy.deepcopy(type_to_json_schema(scalar_ann))
        _validate_flat_property_schema(prop_schema, prop_name=param_name)
        wrapped: dict[str, Any] = {"type": "object", "properties": {param_name: prop_schema}}
        if not nullable:
            wrapped["required"] = [param_name]
        return wrapped, True

    if (
        is_typeddict(inner_type)
        or is_msgspec_struct(inner_type)
        or is_dataclass(inner_type)
        or is_schema_model(inner_type)
    ):
        raw_schema = type_to_json_schema(inner_type)
        unwrapped = unwrap_root_object_schema(raw_schema)
        if unwrapped.get("type") != "object":
            msg = f"MCP form elicitation requires an object schema, got {inner_type!r}"
            raise ValueError(msg)
        return _normalize_and_validate_flat_schema(unwrapped), False

    msg = (
        f"Unsupported type {inner_type!r} for MCP form elicitation; "
        "expected a flat msgspec.Struct, dataclass, TypedDict, or scalar primitive"
    )
    raise ValueError(msg)


def _read_raw_annotations(obj: "Any") -> "dict[str, Any]":
    """Read raw annotations safely across Python 3.10 through 3.14."""
    try:
        raw = inspect.get_annotations(obj)
    except (AttributeError, NameError, TypeError, ValueError):
        raw = None
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        fallback = getattr(obj, "__annotations__", None)
    except (AttributeError, NameError, TypeError, ValueError):
        return {}
    return dict(fallback) if isinstance(fallback, Mapping) else {}


def _build_elicitation_specs(fn: "Callable[..., Any]") -> "tuple[ElicitationParameterSpec, ...]":
    """Inspect `fn` and return ordered declarative `Elicit`/`Resolve` parameter specs."""
    try:
        hints = get_type_hints(fn, include_extras=True)
    except (NameError, TypeError, ValueError):
        hints = _read_raw_annotations(fn)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return ()

    specs: list[ElicitationParameterSpec] = []
    seen_keys: set[str] = set()
    for pname, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        ann = hints.get(pname, param.annotation)
        if ann is inspect.Parameter.empty:
            continue
        inner_type, nullable, marker, _ = _unwrap_elicitation_annotation(ann)
        if marker is None:
            continue
        request_key = marker.request_key if marker.request_key is not None else pname
        if request_key in seen_keys:
            msg = f"Duplicate elicitation request_key {request_key!r} on {fn!r}"
            raise ValueError(msg)
        seen_keys.add(request_key)
        expects_wrapper = isinstance(inner_type, type) and issubclass(inner_type, ElicitationResponse)
        specs.append(
            ElicitationParameterSpec(
                python_name=pname,
                request_key=request_key,
                annotation=ann,
                inner_type=inner_type,
                nullable=nullable,
                expects_response_wrapper=expects_wrapper,
                default=param.default,
                marker=marker,
            )
        )
    return tuple(specs)


def extract_elicitation_specs(fn: "Callable[..., Any]") -> "tuple[ElicitationParameterSpec, ...]":
    """Extract and weak-cache declarative `Elicit` and `Resolve` parameter specs from `fn`.

    Args:
        fn: Target callable whose signature is inspected for `Annotated[..., Elicit|Resolve]`.

    Returns:
        Tuple of `ElicitationParameterSpec` instances in declaration order.
    """
    try:
        cached = _SPEC_CACHE.get(fn)
    except TypeError:
        cached = _SPEC_FALLBACK_CACHE.get(fn)
        if cached is not None:
            return cached
        specs = _build_elicitation_specs(fn)
        if len(_SPEC_FALLBACK_CACHE) >= _MAX_FALLBACK_CACHE_SIZE:
            _SPEC_FALLBACK_CACHE.pop(next(iter(_SPEC_FALLBACK_CACHE)))
        _SPEC_FALLBACK_CACHE[fn] = specs
        return specs
    if cached is not None:
        return cached
    specs = _build_elicitation_specs(fn)
    with contextlib.suppress(TypeError):
        _SPEC_CACHE[fn] = specs
    return specs


def make_elicitation_dependency(
    param_name: "str",
    *,
    default: "Any" = inspect.Parameter.empty,
) -> "Callable[[Request[Any, Any, Any]], Any]":
    """Return a Litestar dependency reading resolved elicitation values from request scope state.

    Args:
        param_name: Python parameter name to read from `context._elicitation_values`.
        default: Optional fallback value returned when invoked outside MCP or without a resolved value.

    Returns:
        Dependency callable accepting `request: Request` suitable for `Provide` or `Provider`.
    """

    def _elicitation_dependency(request: Request[Any, Any, Any]) -> Any:
        scope_state = request.scope.get("state")
        context = scope_state.get(MCP_REQUEST_CONTEXT_STATE_KEY) if isinstance(scope_state, Mapping) else None
        if context is not None:
            values = getattr(context, "_elicitation_values", None)
            if isinstance(values, Mapping) and param_name in values:
                return values[param_name]
        if default is not inspect.Parameter.empty:
            return default
        msg = f"Elicited parameter {param_name!r} was not resolved before handler execution"
        raise RuntimeError(msg)

    return _elicitation_dependency


def _supports_elicitation_mode(client_capabilities: "Any", mode: "Literal['form', 'url']") -> "bool":
    """Return whether `client_capabilities` satisfies the requested elicitation `mode`."""
    if not isinstance(client_capabilities, Mapping):
        return False
    elicitation = client_capabilities.get("elicitation")
    if not isinstance(elicitation, Mapping):
        return False
    if mode == "form":
        return not elicitation or isinstance(elicitation.get("form"), Mapping)
    return isinstance(elicitation.get("url"), Mapping)


def _require_elicitation_capabilities(
    context: "Any",
    specs: "tuple[ElicitationParameterSpec, ...]",
) -> "None":
    """Verify client capabilities for all declarative elicitation modes on `specs`."""
    client_capabilities = getattr(context, "client_capabilities", None) if context is not None else None
    missing_modes: dict[str, dict[str, Any]] = {}
    for spec in specs:
        mode = spec.marker.mode
        if mode is None:
            continue
        if mode not in missing_modes and not _supports_elicitation_mode(client_capabilities, mode):
            missing_modes[mode] = {}
    if missing_modes:
        modes_label = ", ".join(missing_modes)
        raise JSONRPCErrorException(
            JSONRPCError(
                code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                message=f"Tool requires client elicitation capability ({modes_label})",
                data={"requiredCapabilities": {"elicitation": missing_modes}},
            )
        )


def _bind_callable_kwargs(
    fn: "Callable[..., Any]",
    *,
    tool_args: "Mapping[str, Any]",
    context: "Any",
    input_responses: "Any" = None,
    elicitation_id: "str | None" = None,
    include_input_responses: "bool" = False,
) -> "tuple[tuple[Any, ...], dict[str, Any]]":
    """Build positional and keyword arguments for a `Resolve` or URL-builder callable."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return (), {}

    params = list(sig.parameters.values())
    if len(params) == 1 and params[0].kind is inspect.Parameter.POSITIONAL_ONLY:
        return (context,), {}

    request_state = getattr(context, "request_state", None) if context is not None else None
    kwargs: dict[str, Any] = {}
    has_var_kw = False
    for param in params:
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            continue
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            has_var_kw = True
            continue
        pname = param.name
        if pname in ("context", "mcp_context"):
            kwargs[pname] = context
        elif pname == "arguments":
            kwargs[pname] = dict(tool_args)
        elif include_input_responses and pname == "input_responses":
            kwargs[pname] = input_responses
        elif include_input_responses and pname == "request_state":
            kwargs[pname] = request_state
        elif elicitation_id is not None and pname == "elicitation_id":
            kwargs[pname] = elicitation_id
        elif pname in tool_args:
            kwargs[pname] = tool_args[pname]

    if has_var_kw:
        for arg_name, arg_value in tool_args.items():
            kwargs.setdefault(arg_name, arg_value)
    return (), kwargs


async def _resolve_elicitation_url(
    url_or_builder: "str | Callable[..., Any] | None",
    *,
    tool_args: "Mapping[str, Any]",
    context: "Any",
    elicitation_id: "str",
) -> "str":
    """Resolve and validate a static or dynamic HTTP(S) URL for URL-mode elicitation."""
    if isinstance(url_or_builder, str):
        return _validate_elicitation_url(url_or_builder)
    if not callable(url_or_builder):
        msg = "Elicit(mode='url') requires a URL string or callable"
        raise TypeError(msg)
    pos_args, kwargs = _bind_callable_kwargs(
        url_or_builder,
        tool_args=tool_args,
        context=context,
        elicitation_id=elicitation_id,
    )
    raw = url_or_builder(*pos_args, **kwargs)
    if inspect.isawaitable(raw):
        raw = await raw
    if not isinstance(raw, str):
        msg = f"Elicit URL builder must return a string, got {type(raw).__name__}"
        raise TypeError(msg)
    return _validate_elicitation_url(raw)


def _convert_elicited_value(raw_value: "Any", target_type: "Any", *, request_key: "str") -> "Any":
    """Convert raw form payload into `target_type` using non-strict `msgspec.convert`."""
    try:
        return msgspec.convert(raw_value, target_type, strict=False)
    except (msgspec.ValidationError, TypeError, ValueError) as exc:
        raise JSONRPCErrorException(
            JSONRPCError(
                code=INVALID_PARAMS,
                message=f"Invalid elicitation response payload for {request_key!r}: {exc}",
            )
        ) from exc


def _resolve_declined_elicit(
    spec: "ElicitationParameterSpec",
    marker: "Elicit",
    action: "Literal['decline', 'cancel']",
    content_dict: "dict[str, Any] | None",
) -> "Any":
    """Handle a `"decline"` or `"cancel"` response for one `Elicit` parameter."""
    if marker.required_on_decline:
        raise ElicitationDeclinedError(action=action, parameter=spec.python_name)
    if spec.expects_response_wrapper:
        return ElicitationResponse(action=action, content=content_dict, data=None)
    if spec.nullable:
        return None
    raise ElicitationDeclinedError(action=action, parameter=spec.python_name)


def _resolve_accepted_url_elicit(
    spec: "ElicitationParameterSpec",
    content_dict: "dict[str, Any] | None",
) -> "Any":
    """Decode an accepted URL-mode elicitation response for `spec`."""
    if spec.expects_response_wrapper:
        return ElicitationResponse(action="accept", content=content_dict, data=content_dict)
    if spec.inner_type is bool:
        return True
    if spec.inner_type is dict or get_origin(spec.inner_type) is dict:
        return content_dict or {}
    if spec.inner_type is type(None):
        return None
    if content_dict is not None:
        return _convert_elicited_value(content_dict, spec.inner_type, request_key=spec.request_key)
    if spec.nullable:
        return None
    raise JSONRPCErrorException(
        JSONRPCError(
            code=INVALID_PARAMS,
            message=f"URL elicitation {spec.request_key!r} returned no content for {spec.inner_type!r}",
        )
    )


def _resolve_accepted_form_elicit(
    spec: "ElicitationParameterSpec",
    marker: "Elicit",
    content_dict: "dict[str, Any] | None",
) -> "Any":
    """Decode an accepted form-mode elicitation response for `spec`."""
    _, unwrap_single_field = build_elicitation_schema(
        spec.annotation,
        param_name=spec.python_name,
        explicit_schema=marker.requested_schema,
    )
    if spec.expects_response_wrapper:
        data: Any = (
            content_dict[spec.python_name]
            if unwrap_single_field and content_dict is not None and spec.python_name in content_dict
            else content_dict
        )
        return ElicitationResponse(action="accept", content=content_dict, data=data)

    if unwrap_single_field:
        payload = content_dict if content_dict is not None else {}
        if spec.python_name in payload and (payload[spec.python_name] is not None or not spec.nullable):
            return _convert_elicited_value(
                payload[spec.python_name],
                spec.inner_type,
                request_key=spec.request_key,
            )
        if spec.nullable:
            return None
        if spec.default is not inspect.Parameter.empty:
            return spec.default
        raise JSONRPCErrorException(
            JSONRPCError(
                code=INVALID_PARAMS,
                message=f"Missing required field {spec.python_name!r} in elicitation response",
            )
        )

    if content_dict is None:
        if spec.nullable:
            return None
        raise JSONRPCErrorException(
            JSONRPCError(
                code=INVALID_PARAMS,
                message=f"Missing form content for elicitation {spec.request_key!r}",
            )
        )
    return _convert_elicited_value(content_dict, spec.inner_type, request_key=spec.request_key)


def _resolve_answered_elicit(
    spec: "ElicitationParameterSpec",
    marker: "Elicit",
    response: "Any",
) -> "Any":
    """Validate and decode a client response for one `Elicit` parameter."""
    if not isinstance(response, Mapping):
        raise JSONRPCErrorException(
            JSONRPCError(code=INVALID_PARAMS, message=f"Invalid elicitation response for {spec.request_key!r}")
        )
    action = response.get("action")
    if action not in ("accept", "decline", "cancel"):
        raise JSONRPCErrorException(
            JSONRPCError(
                code=INVALID_PARAMS,
                message=f"Invalid elicitation action {action!r} for {spec.request_key!r}",
            )
        )
    raw_content = response.get("content")
    if raw_content is not None and not isinstance(raw_content, Mapping):
        raise JSONRPCErrorException(
            JSONRPCError(code=INVALID_PARAMS, message=f"Invalid elicitation content for {spec.request_key!r}")
        )
    content_dict: dict[str, Any] | None = dict(raw_content) if isinstance(raw_content, Mapping) else None

    if action in ("decline", "cancel"):
        return _resolve_declined_elicit(spec, marker, action, content_dict)
    if marker.mode == "url":
        return _resolve_accepted_url_elicit(spec, content_dict)
    return _resolve_accepted_form_elicit(spec, marker, content_dict)


def _unpack_resolver_states(raw_state: "Any") -> "dict[str, str] | None":
    """Unpack multi-resolver `request_state` envelopes when multiple `Resolve` params challenged."""
    if not isinstance(raw_state, str) or not raw_state.startswith("{"):
        return None
    try:
        decoded = decode_json(raw_state)
    except (TypeError, ValueError, msgspec.DecodeError):
        return None
    if isinstance(decoded, dict):
        nested = decoded.get(_RESOLVE_STATES_ENVELOPE_KEY)
        if isinstance(nested, dict):
            return {str(key): str(value) for key, value in nested.items()}
    return None


def _merge_resolver_states(
    resolver_states: "dict[str, str]",
    *,
    wrap_envelope: "bool" = False,
) -> "str | None":
    """Serialize zero, one, or multiple `Resolve` `request_state` values into a single continuation token."""
    if not resolver_states:
        return None
    if len(resolver_states) == 1 and not wrap_envelope:
        return next(iter(resolver_states.values()))
    return encode_json({_RESOLVE_STATES_ENVELOPE_KEY: resolver_states}).decode("utf-8")


def _context_for_resolver(
    context: "Any",
    request_key: "str",
    per_resolver_states: "dict[str, str] | None",
) -> "Any":
    """Return a context carrying the per-resolver `request_state` when multiple resolvers issued state."""
    if per_resolver_states is None or context is None:
        return context
    state_value = per_resolver_states.get(request_key)
    if is_dataclass(context) and not isinstance(context, type):
        return replace(context, request_state=state_value)
    cloned: Any = copy.copy(context)
    cloned.request_state = state_value
    return cloned


async def _invoke_resolver(
    resolver: "Callable[..., Any]",
    *,
    tool_args: "Mapping[str, Any]",
    context: "Any",
    input_responses: "Any",
) -> "Any":
    """Invoke a sync or async `Resolve` callable with injected context, args, and continuation data."""
    pos_args, kwargs = _bind_callable_kwargs(
        resolver,
        tool_args=tool_args,
        context=context,
        input_responses=input_responses,
        include_input_responses=True,
    )
    result = resolver(*pos_args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def resolve_declarative_elicitations(
    fn: "Callable[..., Any]",
    tool_args: "Mapping[str, Any]",
    context: "Any",
) -> "tuple[MCPInputRequiredResult | None, dict[str, Any]]":
    """Resolve all `Elicit` and `Resolve` parameters on `fn` for the current tool invocation.

    Evaluates all specs in declaration order, batching unanswered challenges into
    a single `MCPInputRequiredResult`. Returns `(None, resolved_values)` once every
    declarative parameter has been satisfied.

    Args:
        fn: Target tool callable inspected for `Elicit` and `Resolve` annotations.
        tool_args: Validated non-elicited tool arguments supplied by the caller.
        context: Active `MCPRequestContext` (or compatible test double).

    Returns:
        Tuple of ``(pending_challenge, resolved_values)``.

    Raises:
        JSONRPCErrorException: If required client elicitation capabilities are missing (`-32021`)
            or supplied `inputResponses` fail validation (`-32602`).
        ElicitationDeclinedError: If a required non-nullable `Elicit` parameter is declined or cancelled.
    """
    specs = extract_elicitation_specs(fn)
    if not specs:
        return None, {}

    _require_elicitation_capabilities(context, specs)

    input_responses = getattr(context, "input_responses", None) if context is not None else None
    per_resolver_states = _unpack_resolver_states(
        getattr(context, "request_state", None) if context is not None else None
    )

    pending_requests: dict[str, dict[str, Any]] = {}
    resolver_states: dict[str, str] = {}
    resolve_count = sum(1 for spec in specs if isinstance(spec.marker, Resolve))
    has_challenge = False
    resolved_values: dict[str, Any] = {}

    for spec in specs:
        marker = spec.marker
        if isinstance(marker, Elicit):
            if isinstance(input_responses, Mapping) and spec.request_key in input_responses:
                resolved_values[spec.python_name] = _resolve_answered_elicit(
                    spec,
                    marker,
                    input_responses[spec.request_key],
                )
                continue
            has_challenge = True
            if marker.mode == "form":
                schema, _ = build_elicitation_schema(
                    spec.annotation,
                    param_name=spec.python_name,
                    explicit_schema=marker.requested_schema,
                )
                pending_requests[spec.request_key] = {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "message": marker.message,
                        "requestedSchema": schema,
                    },
                }
            else:
                elicitation_id = marker.elicitation_id if marker.elicitation_id is not None else secrets.token_hex(16)
                resolved_url = await _resolve_elicitation_url(
                    marker.url,
                    tool_args=tool_args,
                    context=context,
                    elicitation_id=elicitation_id,
                )
                pending_requests[spec.request_key] = {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "url",
                        "elicitationId": elicitation_id,
                        "url": resolved_url,
                        "message": marker.message,
                    },
                }
        else:
            spec_context = _context_for_resolver(context, spec.request_key, per_resolver_states)
            outcome = await _invoke_resolver(
                marker.resolver,
                tool_args=tool_args,
                context=spec_context,
                input_responses=input_responses,
            )
            if isinstance(outcome, MCPInputRequiredResult):
                has_challenge = True
                if outcome.input_requests:
                    other_spec_keys = {other.request_key for other in specs if other is not spec}
                    for req_key, req_payload in outcome.input_requests.items():
                        if req_key in pending_requests or req_key in other_spec_keys:
                            msg = (
                                f"Resolve parameter {spec.python_name!r} emitted conflicting "
                                f"input_requests key {req_key!r}"
                            )
                            raise ValueError(msg)
                        pending_requests[req_key] = copy.deepcopy(req_payload)
                if outcome.request_state is not None:
                    resolver_states[spec.request_key] = outcome.request_state
            else:
                resolved_values[spec.python_name] = outcome

    if has_challenge:
        merged_state = _merge_resolver_states(resolver_states, wrap_envelope=resolve_count > 1)
        return (
            MCPInputRequiredResult(
                input_requests=pending_requests or None,
                request_state=merged_state,
            ),
            {},
        )
    return None, resolved_values

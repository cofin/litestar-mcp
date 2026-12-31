"""Automatic JSON Schema generation for MCP tools."""

import contextlib
import copy
import enum
import inspect
import logging
import re
import typing
import weakref
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import MISSING, dataclass, fields
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, cast, get_args, get_origin
from urllib.parse import unquote

import msgspec
from litestar.dto import AbstractDTO, Mark
from litestar.params import ParameterKwarg
from litestar.response import Response
from litestar.types import Empty
from typing_extensions import NotRequired, ReadOnly, Required, get_type_hints, is_typeddict

from litestar_mcp._compat import (
    get_handler_body_field,
    resolve_handler_data_dto,
    resolve_handler_signature_namespace,
)
from litestar_mcp.core._typing import attrs_nothing
from litestar_mcp.core.typing import (
    attrs_fields,
    is_attrs_schema,
    is_dataclass,
    is_msgspec_struct,
    is_pydantic_model,
)
from litestar_mcp.utils import get_handler_function, strip_docstring_sections
from litestar_mcp.utils.handler_signature import (
    _read_raw_annotations,
    _unwrap_annotated,
    get_advertised_handler_parameters,
    get_typed_tool_parameters,
)

if TYPE_CHECKING:
    from litestar.handlers import BaseRouteHandler

__all__ = (
    "attrs_to_json_schema",
    "basic_type_to_json_schema",
    "cached_mcp_header_fields_for_handler",
    "cached_output_schema_for_handler",
    "cached_schema_for_handler",
    "clear_handler_schema_caches",
    "collection_type_to_json_schema",
    "dataclass_to_json_schema",
    "generate_output_schema_for_handler",
    "generate_schema_for_handler",
    "hoist_definitions",
    "iter_mcp_header_fields",
    "literal_type_to_json_schema",
    "model_to_json_schema",
    "msgspec_to_json_schema",
    "pydantic_to_json_schema",
    "type_to_json_schema",
    "type_to_output_schema",
    "typed_dict_to_json_schema",
    "union_type_to_json_schema",
    "unwrap_root_object_schema",
    "validate_mcp_header_schema",
    "validate_output_schema_arg",
)

_logger = logging.getLogger(__name__)

_REQUIRED_ORIGINS: "tuple[Any, ...]" = tuple(
    marker for marker in (Required, getattr(typing, "Required", None)) if marker is not None
)
_NOT_REQUIRED_ORIGINS: "tuple[Any, ...]" = tuple(
    marker for marker in (NotRequired, getattr(typing, "NotRequired", None)) if marker is not None
)
_READONLY_ORIGINS: "tuple[Any, ...]" = tuple(
    marker for marker in (ReadOnly, getattr(typing, "ReadOnly", None)) if marker is not None
)
_MCP_CONTENT_MODULES: "frozenset[str]" = frozenset({"litestar_mcp.mcp.content"})
_MCP_CONTENT_TYPE_NAMES: "frozenset[str]" = frozenset(
    {
        "MCPBlobResource",
        "MCPInputRequiredResult",
        "MCPResourceLink",
        "MCPToolResult",
    }
)
_MCP_INPUT_REQUIRED_NAMES: "frozenset[str]" = frozenset({"MCPInputRequiredResult"})
_EMPTY_RETURN_MARKERS: "tuple[Any, ...]" = (
    None,
    type(None),
    inspect.Parameter.empty,
    inspect.Signature.empty,
    Empty,
    Any,
    object,
)


@dataclass
class _SchemaBuildState:
    active: "dict[Any, str]"
    referenced: "set[Any]"
    defs: "dict[str, dict[str, Any]]"
    names: "dict[str, Any]"


_schema_build_state: "ContextVar[_SchemaBuildState | None]" = ContextVar(
    "litestar_mcp_schema_build_state",
    default=None,
)


_DEF_NAME_CLEAN_RE = re.compile(r"[^0-9A-Za-z_]")
_MAX_HEADER_SCHEMA_DEPTH = 64
_MAX_HEADER_SCHEMA_VISITS = 10_000
_MAX_FALLBACK_CACHE_SIZE = 256


class _HandlerWeakCache:
    """Cache keyed weakly by route handler with a bounded fallback for unweakrefable doubles."""

    __slots__ = ("_builder", "_fallback", "_weak")

    def __init__(self, builder: "Callable[[BaseRouteHandler], Any]") -> "None":
        self._builder = builder
        self._weak: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
        self._fallback: dict[Any, Any] = {}

    def __call__(self, handler: "BaseRouteHandler") -> "Any":
        try:
            if handler in self._weak:
                return self._weak[handler]
            value = self._builder(handler)
            self._weak[handler] = value
        except TypeError:
            if handler in self._fallback:
                return self._fallback[handler]
            value = self._builder(handler)
            if len(self._fallback) >= _MAX_FALLBACK_CACHE_SIZE:
                self._fallback.pop(next(iter(self._fallback)))
            self._fallback[handler] = value
            return value
        else:
            return value

    def evict(self, handler: "BaseRouteHandler") -> "None":
        """Remove one handler entry from both weak and fallback caches."""
        self._fallback.pop(handler, None)
        with contextlib.suppress(TypeError):
            self._weak.pop(handler, None)

    def cache_clear(self) -> "None":
        self._weak.clear()
        self._fallback.clear()


def _decode_def_ref(ref: "str") -> "str":
    return unquote(ref[len(_DEFS_REF_PREFIX) :]).replace("~1", "/").replace("~0", "~")


def _allocate_schema_def_name(state: "_SchemaBuildState", tp: "Any") -> "str":
    for name, owner in state.names.items():
        if owner == tp:
            return name
    raw_name = getattr(tp, "__name__", None) or "Model"
    cleaned = _DEF_NAME_CLEAN_RE.sub("_", str(raw_name)).strip("_") or "Model"
    candidate = cleaned
    suffix = 2
    while candidate in state.names and state.names[candidate] != tp:
        candidate = f"{cleaned}{suffix}"
        suffix += 1
    state.names[candidate] = tp
    return candidate


def _resolve_structured_field_types(tp: "Any", state: "_SchemaBuildState") -> "dict[str, Any]":
    localns: dict[str, Any] = {}
    tp_name = getattr(tp, "__name__", None)
    if isinstance(tp_name, str) and tp_name:
        localns[tp_name] = tp
    for active_tp in state.active:
        active_name = getattr(active_tp, "__name__", None)
        if isinstance(active_name, str) and active_name:
            localns.setdefault(active_name, active_tp)
    for named_tp in state.names.values():
        named = getattr(named_tp, "__name__", None)
        if isinstance(named, str) and named:
            localns.setdefault(named, named_tp)
    try:
        return get_type_hints(tp, localns=localns or None, include_extras=True)
    except (NameError, TypeError, ValueError):
        resolved = _read_raw_annotations(tp)
        for key, value in list(resolved.items()):
            if isinstance(value, str) and value in localns:
                resolved[key] = localns[value]
        return resolved


def _finalize_root_schema(schema: "dict[str, Any]", state: "_SchemaBuildState") -> "dict[str, Any]":
    if not state.defs or not schema:
        return schema
    result: dict[str, Any] = copy.deepcopy(schema)
    ref = result.get("$ref")
    if isinstance(ref, str) and ref.startswith(_DEFS_REF_PREFIX) and "type" not in result:
        def_name = _decode_def_ref(ref)
        target = state.defs.get(def_name)
        if isinstance(target, Mapping):
            result.pop("$ref", None)
            expanded = copy.deepcopy(dict(target))
            expanded.update(result)
            result = expanded
    existing_defs = result.pop("$defs", None)
    merged_defs: dict[str, Any] = dict(existing_defs) if isinstance(existing_defs, Mapping) else {}
    for name, definition in state.defs.items():
        if name not in merged_defs:
            merged_defs[name] = copy.deepcopy(definition)
    reachable = _collect_reachable_defs(result, merged_defs)
    if reachable:
        result["$defs"] = {name: merged_defs[name] for name in merged_defs if name in reachable}
    return result


def basic_type_to_json_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Convert basic Python types to JSON Schema format."""
    if annotation is str:
        return {"type": "string"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is bool:
        return {"type": "boolean"}
    return None


def collection_type_to_json_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Convert collection types (list, dict, set) to JSON Schema format."""
    origin = get_origin(annotation)

    if annotation is list or origin is list:
        args = get_args(annotation)
        if args:
            return {"type": "array", "items": type_to_json_schema(args[0])}
        return {"type": "array"}

    if annotation is dict or origin is dict:
        return {"type": "object"}

    if annotation is set or origin is set:
        args = get_args(annotation)
        if args:
            return {"type": "array", "items": type_to_json_schema(args[0]), "uniqueItems": True}
        return {"type": "array", "uniqueItems": True}

    return None


def pydantic_to_json_schema(model: "Any") -> "dict[str, Any]":
    """Convert Pydantic model to JSON Schema format."""
    schema: dict[str, Any] = model.model_json_schema()
    return schema


def msgspec_to_json_schema(struct_type: "Any") -> "dict[str, Any]":
    """Generate JSON Schema 2020-12 for a msgspec.Struct via msgspec's built-in.

    Delegates to ``msgspec.json.schema`` which provides full JSON Schema
    2020-12 coverage including ``$defs`` for nested Structs, Enum support,
    tagged-union discriminators, and ``msgspec.Meta`` constraint translation.
    """
    return msgspec.json.schema(struct_type)


def _convert_cycle_safe_object(
    structured_type: "Any",
    builder: "typing.Callable[[_SchemaBuildState], dict[str, Any]]",
) -> "dict[str, Any]":
    existing_state = _schema_build_state.get()
    is_root = existing_state is None
    state = (
        existing_state
        if existing_state is not None
        else _SchemaBuildState(active={}, referenced=set(), defs={}, names={})
    )
    token = _schema_build_state.set(state) if is_root else None
    try:
        active_name = state.active.get(structured_type)
        if active_name is not None:
            state.referenced.add(structured_type)
            return {"$ref": f"{_DEFS_REF_PREFIX}{active_name}"}
        def_name = _allocate_schema_def_name(state, structured_type)
        if def_name in state.defs and structured_type in state.referenced:
            built: dict[str, Any] = {"$ref": f"{_DEFS_REF_PREFIX}{def_name}"}
            return _finalize_root_schema(built, state) if is_root else built
        state.active[structured_type] = def_name
        try:
            schema = builder(state)
        finally:
            state.active.pop(structured_type, None)
        if structured_type in state.referenced:
            state.defs[def_name] = copy.deepcopy(schema)
            if not is_root:
                return {"$ref": f"{_DEFS_REF_PREFIX}{def_name}"}
        return _finalize_root_schema(schema, state) if is_root else schema
    finally:
        if token is not None:
            _schema_build_state.reset(token)


def _structured_fields_to_json_schema(
    cls: "Any",
    class_fields: "Any",
    is_required: "Callable[[Any], bool]",
) -> "dict[str, Any]":
    def _build(state: "_SchemaBuildState") -> "dict[str, Any]":
        hints = _resolve_structured_field_types(cls, state)
        properties: dict[str, Any] = {}
        required: list[str] = []
        for item in class_fields:
            field_type = hints.get(item.name, item.type)
            properties[item.name] = type_to_json_schema(field_type)
            if is_required(item):
                required.append(item.name)
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        return schema

    return _convert_cycle_safe_object(cls, _build)


def dataclass_to_json_schema(dataclass_type: "Any") -> "dict[str, Any]":
    """Convert dataclass to JSON Schema format."""
    return _structured_fields_to_json_schema(
        dataclass_type,
        fields(dataclass_type),
        lambda item: item.default is MISSING and item.default_factory is MISSING,
    )


def attrs_to_json_schema(attrs_type: "Any") -> "dict[str, Any]":
    """Convert attrs class to JSON Schema format."""
    return _structured_fields_to_json_schema(
        attrs_type,
        attrs_fields(attrs_type),
        lambda item: item.default is attrs_nothing,
    )


def typed_dict_to_json_schema(typed_dict_type: "Any") -> "dict[str, Any]":
    """Convert a `typing.TypedDict` or `typing_extensions.TypedDict` to JSON Schema format."""
    if not is_typeddict(typed_dict_type):
        return {}

    def _build(state: "_SchemaBuildState") -> "dict[str, Any]":
        hints = _resolve_structured_field_types(typed_dict_type, state)
        raw_required = getattr(typed_dict_type, "__required_keys__", None)
        default_total = bool(getattr(typed_dict_type, "__total__", True))
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field_name, field_annotation in hints.items():
            base_required = field_name in raw_required if isinstance(raw_required, (set, frozenset)) else default_total
            inner_type, is_required, metas = _unwrap_typed_dict_field(field_annotation, default_required=base_required)
            field_schema = copy.deepcopy(type_to_json_schema(inner_type))
            _apply_annotation_metas(field_schema, metas)
            properties[field_name] = field_schema
            if is_required:
                required.append(field_name)
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        return schema

    return _convert_cycle_safe_object(typed_dict_type, _build)


def model_to_json_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Convert a model class (Pydantic, msgspec, attrs, dataclass) to JSON Schema format.

    This is the main entry point for structured type conversion.
    """
    if is_pydantic_model(annotation):
        return pydantic_to_json_schema(annotation)

    if is_msgspec_struct(annotation):
        return msgspec_to_json_schema(annotation)

    if is_attrs_schema(annotation):
        return attrs_to_json_schema(annotation)

    if is_dataclass(annotation):
        return dataclass_to_json_schema(annotation)

    return None


def union_type_to_json_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Convert Union types (including Optional and `NoneType`) to JSON Schema format."""
    origin = get_origin(annotation)

    if annotation is type(None) or origin is type(None):
        return {"type": "null"}

    if origin in {Union, UnionType}:
        args = get_args(annotation)
        if len(args) == 1:
            return type_to_json_schema(args[0])
        any_of = []
        for arg in args:
            if arg is type(None):
                any_of.append({"type": "null"})
            else:
                any_of.append(type_to_json_schema(arg))
        return {"anyOf": any_of}

    return None


def type_to_json_schema(annotation: "Any") -> "dict[str, Any]":
    """Convert a Python type annotation to JSON Schema format.

    Args:
        annotation: Python type annotation to convert.

    Returns:
        JSON Schema dictionary for the type.
    """
    existing_state = _schema_build_state.get()
    is_root = existing_state is None
    state = (
        existing_state
        if existing_state is not None
        else _SchemaBuildState(active={}, referenced=set(), defs={}, names={})
    )
    token = _schema_build_state.set(state) if is_root else None
    try:
        schema = _type_to_json_schema_inner(annotation, state)
        return _finalize_root_schema(schema, state) if is_root else schema
    finally:
        if token is not None:
            _schema_build_state.reset(token)


def _type_to_json_schema_inner(annotation: "Any", state: "_SchemaBuildState") -> "dict[str, Any]":
    if annotation is None or annotation == inspect.Parameter.empty:
        return {"type": "object", "description": "No type annotation provided"}

    inner, metas = _unwrap_outer_annotated(annotation)
    if inner is not annotation:
        schema = type_to_json_schema(inner)
        _apply_annotation_metas(schema, metas)
        return schema

    if isinstance(annotation, str):
        for active_tp in state.active:
            if getattr(active_tp, "__name__", None) == annotation:
                annotation = active_tp
                break
        else:
            for named_tp in state.names.values():
                if getattr(named_tp, "__name__", None) == annotation:
                    annotation = named_tp
                    break
            else:
                annotation = _resolve_string_annotation(annotation)
                if isinstance(annotation, dict):
                    return annotation

    for converter in (
        basic_type_to_json_schema,
        collection_type_to_json_schema,
        literal_type_to_json_schema,
        typed_dict_to_json_schema,
        model_to_json_schema,
    ):
        if result := converter(annotation):
            return result

    return union_type_to_json_schema(annotation) or {
        "type": "object",
        "description": "Parameter of type " + str(annotation),
    }


def literal_type_to_json_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Describe ``Literal[...]`` and ``Enum`` annotations as JSON Schema ``enum`` constraints."""
    if get_origin(annotation) is Literal:
        values = list(get_args(annotation))
    elif isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        values = [member.value for member in annotation]
    else:
        return None
    schema: dict[str, Any] = {"enum": values}
    kinds = {type(value) for value in values}
    if kinds == {str}:
        schema["type"] = "string"
    elif kinds == {bool}:
        schema["type"] = "boolean"
    elif kinds == {int}:
        schema["type"] = "integer"
    return schema


def _rename_dto_field_name(name: "str", strategy: "Any") -> "str":
    """Apply a Litestar DTO ``rename_strategy`` (built-in string or callable) to ``name``."""
    if strategy is None:
        return name
    if callable(strategy):
        return str(strategy(name))
    strategies: dict[str, Callable[[str], str]] = {
        "upper": str.upper,
        "lower": str.lower,
        "camel": lambda s: s.split("_")[0] + "".join(part.capitalize() for part in s.split("_")[1:]),
        "pascal": lambda s: "".join(part.capitalize() for part in s.split("_")),
    }
    transform = strategies.get(strategy)
    return transform(name) if transform is not None else name


def _is_dto_field_excluded(
    full_path: "str",
    field_name: "str",
    dto_field: "Any",
    config: "Any",
) -> "bool":
    """Return whether a DTO input field should be omitted from the write schema."""
    mark = getattr(dto_field, "mark", None)
    if mark in (Mark.READ_ONLY, Mark.PRIVATE, "read-only", "private"):
        return True
    if getattr(config, "underscore_fields_private", True) and field_name.startswith("_"):
        return True
    exclude = getattr(config, "exclude", None) or ()
    if full_path in exclude or (field_name == full_path and field_name in exclude):
        return True
    include = getattr(config, "include", None) or ()
    if include:
        prefix_dot = f"{full_path}."
        if full_path not in include and not any(item.startswith(prefix_dot) for item in include):
            return True
    return False


def _build_dto_object_schema(
    dto_cls: "type[AbstractDTO[Any]]",
    model_type: "Any",
    config: "Any",
    *,
    prefix: "str" = "",
    depth: "int" = 0,
) -> "dict[str, Any]":
    """Build a JSON Schema object for ``model_type`` honoring ``dto_cls.config`` and ``DTOField`` marks."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    rename_fields = getattr(config, "rename_fields", None) or {}
    rename_strategy = getattr(config, "rename_strategy", None)
    max_nested_depth = getattr(config, "max_nested_depth", 1)
    is_partial = bool(getattr(config, "partial", False))

    for field_def in dto_cls.generate_field_definitions(model_type):
        full_path = f"{prefix}.{field_def.name}" if prefix else field_def.name
        if _is_dto_field_excluded(full_path, field_def.name, field_def.dto_field, config):
            continue

        wire_name = rename_fields.get(field_def.name)
        if wire_name is None:
            wire_name = _rename_dto_field_name(field_def.name, rename_strategy)

        if dto_cls.detect_nested_field(field_def):
            if depth >= max_nested_depth:
                continue
            nested_model = dto_cls.resolve_model_type(field_def)
            prop_schema = _build_dto_object_schema(
                dto_cls,
                nested_model.annotation,
                config,
                prefix=full_path,
                depth=depth + 1,
            )
        else:
            raw_type = field_def.raw if field_def.raw is not Empty else field_def.annotation
            prop_schema = type_to_json_schema(raw_type)

        properties[wire_name] = prop_schema
        has_default = field_def.default is not Empty or field_def.default_factory is not None
        if not is_partial and not has_default:
            required.append(wire_name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    if getattr(config, "forbid_unknown_fields", False):
        schema["additionalProperties"] = False
    return schema


def _dto_input_schema_for_field(
    dto_cls: "type[AbstractDTO[Any]]",
    body_field: "Any",
) -> "dict[str, Any] | None":
    """Generate a write-purpose JSON Schema from ``dto_cls`` using public ``AbstractDTO`` APIs."""
    try:
        model_field = dto_cls.resolve_model_type(body_field)
        config = dto_cls.config
    except Exception:
        _logger.debug("Falling back to raw schema for DTO %r", dto_cls, exc_info=True)
        return None

    origin = getattr(model_field, "origin", None)
    inner_types = getattr(model_field, "inner_types", ())
    if (
        isinstance(origin, type)
        and issubclass(origin, (list, tuple, set, frozenset, Sequence))
        and not issubclass(origin, (str, bytes, bytearray))
        and inner_types
    ):
        try:
            item_model = dto_cls.resolve_model_type(inner_types[0])
            item_schema = _build_dto_object_schema(dto_cls, item_model.annotation, config)
        except Exception:
            _logger.debug("Falling back to raw array schema for DTO %r", dto_cls, exc_info=True)
            return None
        return {"type": "array", "items": item_schema}

    try:
        return _build_dto_object_schema(dto_cls, model_field.annotation, config)
    except Exception:
        _logger.debug("Falling back to raw object schema for DTO %r", dto_cls, exc_info=True)
        return None


def generate_schema_for_handler(handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Generate a JSON Schema for an MCP tool handler.

    Args:
        handler: The route handler to generate schema for.

    Returns:
        JSON Schema dictionary describing the tool's input parameters.
    """
    try:
        fn = get_handler_function(handler)
    except AttributeError:
        fn = handler

    advertised_params = get_advertised_handler_parameters(handler)
    typed_tool = get_typed_tool_parameters(handler) is not None
    body_field = get_handler_body_field(handler) if not typed_tool else None
    body_name = getattr(body_field, "name", None) if body_field is not None else None
    raw_data_dto = resolve_handler_data_dto(handler) if body_field is not None else None
    data_dto = raw_data_dto if (isinstance(raw_data_dto, type) and issubclass(raw_data_dto, AbstractDTO)) else None

    properties: dict[str, Any] = {}
    required: list[str] = []

    for param in advertised_params:
        dto_schema = (
            _dto_input_schema_for_field(data_dto, body_field)
            if (data_dto is not None and body_field is not None and param.python_name == body_name)
            else None
        )
        prop_schema = dto_schema if dto_schema is not None else type_to_json_schema(param.annotation)
        _, metas = _unwrap_annotated(param.annotation)
        if param.default is not inspect.Parameter.empty and any(getattr(m, "const", False) for m in metas):
            prop_schema["const"] = param.default
        if param.description and "description" not in prop_schema:
            prop_schema["description"] = param.description
        if typed_tool:
            properties.setdefault(param.wire_name, prop_schema)
        else:
            properties[param.wire_name] = prop_schema

        if param.required and param.wire_name not in required:
            required.append(param.wire_name)

    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }

    if required:
        schema["required"] = required

    fn_name = getattr(fn, "__name__", "unknown_function")
    handler_desc = getattr(handler, "description", None) or getattr(handler, "summary", None)
    fn_doc = getattr(fn, "__doc__", None)
    cleaned_doc = (
        handler_desc.strip()
        if isinstance(handler_desc, str) and handler_desc.strip()
        else (strip_docstring_sections(fn_doc) if isinstance(fn_doc, str) else "")
    )
    if cleaned_doc:
        schema["description"] = "Input parameters for " + str(fn_name) + ": " + cleaned_doc
    else:
        schema["description"] = "Input parameters for " + str(fn_name)

    definitions: dict[str, Any] = {}
    hoist_definitions(properties, definitions)
    if definitions:
        schema["$defs"] = definitions

    return schema


_INPUT_SCHEMA_CACHE = _HandlerWeakCache(generate_schema_for_handler)
_HEADER_FIELDS_CACHE = _HandlerWeakCache(lambda h: tuple(iter_mcp_header_fields(cached_schema_for_handler(h))))


def cached_schema_for_handler(handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Return `generate_schema_for_handler` output, computed once per handler.

    The returned schema is shared between callers and must not be mutated.
    """
    return cast("dict[str, Any]", _INPUT_SCHEMA_CACHE(handler))


def cached_mcp_header_fields_for_handler(
    handler: "BaseRouteHandler",
) -> "tuple[tuple[tuple[str, ...], str, dict[str, Any]], ...]":
    """Return cached ``x-mcp-header`` property descriptors for a route handler."""
    return cast("tuple[tuple[tuple[str, ...], str, dict[str, Any]], ...]", _HEADER_FIELDS_CACHE(handler))


def validate_output_schema_arg(output_schema: "Any") -> "dict[str, Any] | bool | None":
    """Validate and unwrap an explicit ``output_schema`` argument into a root object schema, bool, or None."""
    if output_schema is None or isinstance(output_schema, bool):
        return output_schema
    if isinstance(output_schema, Mapping):
        resolved = unwrap_root_object_schema(dict(output_schema))
        if resolved.get("type") != "object":
            msg = "output_schema mapping must resolve to root type 'object'"
            raise ValueError(msg)
        return resolved
    msg = "output_schema must be a mapping, bool, or None"
    raise TypeError(msg)


def unwrap_root_object_schema(schema: "dict[str, Any]") -> "dict[str, Any]":
    """Unwrap root `#/$defs/<Name>` envelopes into a root schema while retaining reachable `$defs`.

    Input schemas and nested `$defs` are deep-copied so cached model definitions
    are never mutated in place. Top-level metadata keys (`title`, `description`,
    `examples`, `$schema`) already present on `schema` take precedence over keys
    defined inside the referenced `$defs` target.
    """
    result: dict[str, Any] = copy.deepcopy(dict(schema))
    raw_defs = result.pop("$defs", None)
    defs: dict[str, Any] = dict(raw_defs) if isinstance(raw_defs, Mapping) else {}
    for def_value in list(defs.values()):
        hoist_definitions(def_value, defs)
    hoist_definitions(result, defs)

    visited_refs: set[str] = set()
    while "$ref" in result and "type" not in result:
        ref = result.get("$ref")
        if not isinstance(ref, str) or not ref.startswith(_DEFS_REF_PREFIX) or ref in visited_refs:
            break
        def_name = _decode_def_ref(ref)
        target = defs.get(def_name)
        if not isinstance(target, Mapping):
            break
        visited_refs.add(ref)
        result.pop("$ref", None)
        merged: dict[str, Any] = copy.deepcopy(dict(target))
        merged.update(result)
        result = merged
        hoist_definitions(result, defs)

    reachable = _collect_reachable_defs(result, defs)
    if reachable:
        result["$defs"] = {name: defs[name] for name in defs if name in reachable}
    return result


def type_to_output_schema(annotation: "Any") -> "dict[str, Any] | None":
    """Synthesize an MCP-compliant root `"type": "object"` JSON Schema for a return annotation.

    Returns `None` for missing, scalar, array, nullable, `Response`, or MCP
    content-helper annotations that do not map to a single root JSON object.
    """
    inner, metas = _unwrap_outer_annotated(annotation)
    if _is_non_schema_return(inner):
        return None

    origin = get_origin(inner)
    if origin in {Union, UnionType}:
        remaining = [arg for arg in get_args(inner) if not _is_input_required_member(arg)]
        sub = type_to_output_schema(remaining[0]) if len(remaining) == 1 else None
        if sub is None:
            return None
        merged = copy.deepcopy(sub)
        _apply_annotation_metas(merged, metas)
        return merged if merged.get("type") == "object" else None

    try:
        if is_typeddict(inner):
            raw_schema: dict[str, Any] | None = typed_dict_to_json_schema(inner)
        elif inner is dict or origin is dict:
            raw_schema = {"type": "object"}
        else:
            raw_schema = model_to_json_schema(inner)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Skipping automatic outputSchema synthesis for %r: %s", inner, exc)
        raw_schema = None

    if not raw_schema:
        return None
    schema = unwrap_root_object_schema(raw_schema)
    if is_dataclass(inner) and "description" not in schema:
        raw_doc = inspect.getdoc(inner)
        inner_name = getattr(inner, "__name__", None)
        if raw_doc and (inner_name is None or not raw_doc.startswith(f"{inner_name}(")):
            schema["description"] = raw_doc
    _apply_annotation_metas(schema, metas)
    return schema if schema.get("type") == "object" else None


def generate_output_schema_for_handler(handler: "BaseRouteHandler") -> "dict[str, Any] | None":
    """Generate an MCP `outputSchema` for a route handler's return annotation, or `None`."""
    return type_to_output_schema(_extract_handler_return_annotation(handler))


_OUTPUT_SCHEMA_CACHE = _HandlerWeakCache(generate_output_schema_for_handler)


def cached_output_schema_for_handler(handler: "BaseRouteHandler") -> "dict[str, Any] | None":
    """Return `generate_output_schema_for_handler` output, computed once per handler.

    Callers must `copy.deepcopy` the returned dictionary before mutating
    `properties` or `$defs`.
    """
    return cast("dict[str, Any] | None", _OUTPUT_SCHEMA_CACHE(handler))


def clear_handler_schema_caches(handlers: "Sequence[BaseRouteHandler] | None" = None) -> "None":
    """Evict cached handler schemas on shutdown so slotted Litestar 3 handlers are not retained."""
    if handlers is None:
        _INPUT_SCHEMA_CACHE.cache_clear()
        _HEADER_FIELDS_CACHE.cache_clear()
        _OUTPUT_SCHEMA_CACHE.cache_clear()
        return
    for cache in (_INPUT_SCHEMA_CACHE, _HEADER_FIELDS_CACHE, _OUTPUT_SCHEMA_CACHE):
        for handler in handlers:
            cache.evict(handler)


_DEFS_REF_PREFIX = "#/$defs/"


def hoist_definitions(node: "Any", definitions: "dict[str, Any]") -> "None":
    """Move every nested ``$defs`` block into ``definitions``, the root schema's ``$defs``.

    Model schemas from pydantic and msgspec are standalone documents whose
    ``#/$defs/...`` references resolve against their own root. Nested under a
    tool's ``properties`` they would point nowhere, so their definitions move to
    the tool schema's root. A name already taken by a different definition is
    renamed, and the references inside that model's subtree are rewritten.
    """
    if isinstance(node, list):
        for item in node:
            hoist_definitions(item, definitions)
        return
    if not isinstance(node, dict):
        return
    local = node.pop("$defs", None)
    if isinstance(local, dict):
        renames: dict[str, str] = {}
        allocated: set[str] = set()
        for name, definition in cast("dict[str, Any]", local).items():
            target = name
            suffix = 2
            while (
                (target in definitions and definitions[target] != definition)
                or (target != name and target in local)
                or target in allocated
            ):
                target = f"{name}{suffix}"
                suffix += 1
            allocated.add(target)
            if target != name:
                renames[name] = target
        if renames:
            _rename_refs(node, renames)
            _rename_refs(local, renames)
        for name, definition in cast("dict[str, Any]", local).items():
            hoist_definitions(definition, definitions)
            definitions.setdefault(renames.get(name, name), definition)
    for value in node.values():
        hoist_definitions(value, definitions)


_HEADER_TOKEN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def iter_mcp_header_fields(
    schema: "dict[str, Any]",
    path: "tuple[str, ...]" = (),
    defs: "dict[str, Any] | None" = None,
    visited_refs: "frozenset[str]" = frozenset(),
) -> "list[tuple[tuple[str, ...], str, dict[str, Any]]]":
    """Return statically reachable ``x-mcp-header`` schema properties."""
    schema_defs = schema.get("$defs")
    root_defs: dict[str, Any] = defs if defs is not None else (schema_defs if isinstance(schema_defs, dict) else {})
    fields_out: list[tuple[tuple[str, ...], str, dict[str, Any]]] = []
    no_header_defs: set[str] = set()
    walker = _HeaderFieldWalker(root_defs=root_defs, fields_out=fields_out, no_header_defs=no_header_defs)
    walker.walk(schema, path, visited_refs, 0)
    return fields_out


@dataclass(slots=True)
class _HeaderFieldWalker:
    root_defs: "dict[str, Any]"
    fields_out: "list[tuple[tuple[str, ...], str, dict[str, Any]]]"
    no_header_defs: "set[str]"
    visits: "int" = 0

    def walk(
        self,
        node: "dict[str, Any]",
        cur_path: "tuple[str, ...]",
        active_refs: "frozenset[str]",
        depth: "int",
        *,
        declared_header: "str | None" = None,
    ) -> "bool":
        if depth > _MAX_HEADER_SCHEMA_DEPTH or self.visits >= _MAX_HEADER_SCHEMA_VISITS:
            return False
        self.visits += 1
        found_ref = self._walk_ref(node, cur_path, active_refs, depth, declared_header)
        found_props = self._walk_properties(node, cur_path, active_refs, depth)
        found_comb = self._walk_combinators(node, cur_path, active_refs, depth, declared_header)
        return found_ref or found_props or found_comb

    def _walk_ref(
        self,
        node: "dict[str, Any]",
        cur_path: "tuple[str, ...]",
        active_refs: "frozenset[str]",
        depth: "int",
        declared_header: "str | None",
    ) -> "bool":
        ref = node.get("$ref")
        if (
            not isinstance(ref, str)
            or not ref.startswith(_DEFS_REF_PREFIX)
            or ref in active_refs
            or ref in self.no_header_defs
        ):
            return False
        target = self.root_defs.get(_decode_def_ref(ref))
        if not isinstance(target, dict):
            return False
        target_header = target.get("x-mcp-header")
        emitted = False
        if cur_path and isinstance(target_header, str) and target_header != declared_header:
            self.fields_out.append((cur_path, target_header, target))
            emitted = True
        next_header = target_header if isinstance(target_header, str) else declared_header
        child_found = self.walk(target, cur_path, active_refs | {ref}, depth + 1, declared_header=next_header)
        if emitted or child_found:
            return True
        if (
            self.visits < _MAX_HEADER_SCHEMA_VISITS
            and depth < _MAX_HEADER_SCHEMA_DEPTH
            and (not active_refs or not isinstance(target_header, str))
        ):
            self.no_header_defs.add(ref)
        return False

    def _walk_properties(
        self,
        node: "dict[str, Any]",
        cur_path: "tuple[str, ...]",
        active_refs: "frozenset[str]",
        depth: "int",
    ) -> "bool":
        properties = node.get("properties")
        if not isinstance(properties, dict):
            return False
        found = False
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str) or not isinstance(property_schema, dict):
                continue
            property_path = (*cur_path, property_name)
            header_name = property_schema.get("x-mcp-header")
            if isinstance(header_name, str):
                self.fields_out.append((property_path, header_name, property_schema))
                found = True
            next_header = header_name if isinstance(header_name, str) else None
            if self.walk(property_schema, property_path, active_refs, depth + 1, declared_header=next_header):
                found = True
        return found

    def _walk_combinators(
        self,
        node: "dict[str, Any]",
        cur_path: "tuple[str, ...]",
        active_refs: "frozenset[str]",
        depth: "int",
        declared_header: "str | None",
    ) -> "bool":
        found = False
        for combinator in ("anyOf", "oneOf", "allOf"):
            branches = node.get(combinator)
            if not isinstance(branches, list):
                continue
            for branch in branches:
                if isinstance(branch, dict) and self.walk(
                    branch,
                    cur_path,
                    active_refs,
                    depth + 1,
                    declared_header=declared_header,
                ):
                    found = True
        return found


def validate_mcp_header_schema(schema: "dict[str, Any]") -> "None":
    """Validate all custom MCP header annotations in one tool schema."""
    seen: set[str] = set()
    for path, header_name, property_schema in iter_mcp_header_fields(schema):
        if not header_name or _HEADER_TOKEN.fullmatch(header_name) is None:
            msg = f"Invalid x-mcp-header value {header_name!r} at {'.'.join(path)}"
            raise ValueError(msg)
        normalized = header_name.lower()
        if normalized in seen:
            msg = f"Duplicate x-mcp-header value {header_name!r}"
            raise ValueError(msg)
        seen.add(normalized)
        raw_type = property_schema.get("type")
        if isinstance(raw_type, list):
            schema_types: set[Any] = {item for item in raw_type if isinstance(item, str) and item != "null"}
        else:
            schema_types = {raw_type}
        any_of = property_schema.get("anyOf")
        if isinstance(any_of, list):
            schema_types = set()
            for member in any_of:
                if not isinstance(member, dict):
                    continue
                member_type = member.get("type")
                if isinstance(member_type, list):
                    schema_types.update(item for item in member_type if isinstance(item, str))
                else:
                    schema_types.add(member_type)
            schema_types.discard("null")
        if schema_types not in ({"string"}, {"integer"}, {"boolean"}):
            msg = f"x-mcp-header at {'.'.join(path)} must annotate a string, integer, or boolean"
            raise ValueError(msg)


def _rename_refs(node: "Any", renames: "dict[str, str]") -> "None":
    if isinstance(node, list):
        for item in node:
            _rename_refs(item, renames)
        return
    if not isinstance(node, dict):
        return
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith(_DEFS_REF_PREFIX):
        name = _decode_def_ref(ref)
        if name in renames:
            node["$ref"] = _DEFS_REF_PREFIX + renames[name]
    for value in node.values():
        _rename_refs(value, renames)


_META_FIELD_MAP: "tuple[tuple[str, str], ...]" = (
    ("description", "description"),
    ("title", "title"),
    ("examples", "examples"),
    ("ge", "minimum"),
    ("le", "maximum"),
    ("gt", "exclusiveMinimum"),
    ("lt", "exclusiveMaximum"),
    ("min_length", "minLength"),
    ("max_length", "maxLength"),
    ("pattern", "pattern"),
    ("multiple_of", "multipleOf"),
)


def _merge_meta_fields(schema: "dict[str, Any]", meta: "Any", extra_attr: "str") -> "None":
    """Copy non-None fields from `meta` into `schema` using JSON Schema names."""
    for attr, key in _META_FIELD_MAP:
        value = getattr(meta, attr, None)
        if value is None:
            continue
        if key == "examples" and not isinstance(value, list):
            schema[key] = [value]
        else:
            schema[key] = value
    extra_schema = getattr(meta, extra_attr, None)
    if isinstance(extra_schema, dict):
        schema.update(extra_schema)


def _apply_annotation_metas(schema: "dict[str, Any]", metas: "list[Any]") -> "None":
    """Apply `ParameterKwarg` and `msgspec.Meta` metadata objects to `schema`."""
    for meta in metas:
        if isinstance(meta, ParameterKwarg):
            _merge_meta_fields(schema, meta, "schema_extra")
        elif isinstance(meta, msgspec.Meta):
            _merge_meta_fields(schema, meta, "extra_json_schema")


def _unwrap_outer_annotated(annotation: "Any") -> "tuple[Any, list[Any]]":
    """Unwrap nested outer `Annotated[T, ...]` wrappers without altering unions."""
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if not args:
            return annotation, []
        inner, nested_metas = _unwrap_outer_annotated(args[0])
        return inner, [*nested_metas, *args[1:]]
    return annotation, []


def _unwrap_typed_dict_field(
    annotation: "Any",
    *,
    default_required: "bool",
) -> "tuple[Any, bool, list[Any]]":
    """Unwrap `Annotated`, `Required`, `NotRequired`, and `ReadOnly` markers on a `TypedDict` field."""
    current = annotation
    required_override: bool | None = None
    outer_to_inner_groups: list[tuple[Any, ...]] = []
    while True:
        origin = get_origin(current)
        args = get_args(current)
        if origin is Annotated and args:
            outer_to_inner_groups.append(args[1:])
            current = args[0]
            continue
        if origin in _REQUIRED_ORIGINS and args:
            if required_override is None:
                required_override = True
            current = args[0]
            continue
        if origin in _NOT_REQUIRED_ORIGINS and args:
            if required_override is None:
                required_override = False
            current = args[0]
            continue
        if origin in _READONLY_ORIGINS and args:
            current = args[0]
            continue
        break
    metas: list[Any] = [meta for group in reversed(outer_to_inner_groups) for meta in group]
    is_required = default_required if required_override is None else required_override
    return current, is_required, metas


def _collect_reachable_defs(root: "Any", defs: "Mapping[str, Any]") -> "set[str]":
    """Return names in `defs` transitively referenced by `#/$defs/<Name>` pointers in `root`."""
    reachable: set[str] = set()

    def _walk(node: "Any") -> "None":
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, Mapping):
            return
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_DEFS_REF_PREFIX):
            def_name = _decode_def_ref(ref)
            if def_name in defs and def_name not in reachable:
                reachable.add(def_name)
                _walk(defs[def_name])
        for key, value in node.items():
            if key == "$defs":
                continue
            _walk(value)

    _walk(root)
    return reachable


def _is_mcp_content_type(tp: "Any", *, names: "frozenset[str]" = _MCP_CONTENT_TYPE_NAMES) -> "bool":
    """Return whether `tp` is a class from `litestar_mcp.mcp.content` matching `names`."""
    return getattr(tp, "__module__", None) in _MCP_CONTENT_MODULES and getattr(tp, "__name__", None) in names


def _is_non_schema_return(tp: "Any") -> "bool":
    """Return whether `tp` represents an empty, unstructured, HTTP `Response`, or MCP helper return."""
    if any(tp is marker for marker in _EMPTY_RETURN_MARKERS):
        return True
    if isinstance(tp, str):
        return True
    if tp is Response or get_origin(tp) is Response:
        return True
    return _is_mcp_content_type(tp)


def _is_input_required_member(tp: "Any") -> "bool":
    """Return whether union member `tp` is `MCPInputRequiredResult`."""
    inner, _ = _unwrap_outer_annotated(tp)
    return _is_mcp_content_type(inner, names=_MCP_INPUT_REQUIRED_NAMES)


def _extract_handler_return_annotation(handler: "BaseRouteHandler") -> "Any":
    """Extract a route handler's return annotation while preserving `Annotated` metadata."""
    ret_annotation: Any = inspect.Signature.empty
    parsed_sig: Any = None
    with contextlib.suppress(Exception):
        parsed_sig = handler.parsed_fn_signature
    if parsed_sig is not None:
        return_type = getattr(parsed_sig, "return_type", None)
        if return_type is not None:
            raw = getattr(return_type, "raw", inspect.Signature.empty)
            ann = getattr(return_type, "annotation", inspect.Signature.empty)
            ret_annotation = ann if isinstance(raw, str) and not isinstance(ann, str) else raw
    if ret_annotation is not inspect.Signature.empty and not isinstance(ret_annotation, str):
        return ret_annotation

    try:
        fn: Any = inspect.unwrap(get_handler_function(handler))
    except (AttributeError, ValueError):
        fn = handler

    localns: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        localns.update(resolve_handler_signature_namespace(handler))
    raw_ns = getattr(handler, "signature_namespace", None)
    if isinstance(raw_ns, Mapping):
        for key, value in raw_ns.items():
            localns.setdefault(key, value)

    try:
        hints = get_type_hints(fn, localns=localns or None, include_extras=True)
    except (NameError, TypeError, ValueError):
        raw_annotations = _read_raw_annotations(fn)
        raw_ret = raw_annotations.get("return", inspect.Signature.empty)
        if isinstance(raw_ret, str) and raw_ret in localns:
            return localns[raw_ret]
        return raw_ret
    return hints.get("return", inspect.Signature.empty)


def _resolve_string_annotation(annotation: "str") -> "Any":
    """Resolve a string annotation to a Python type or fallback object schema."""
    basic_types = {
        "int": int,
        "str": str,
        "float": float,
        "bool": bool,
        "list": list,
        "dict": dict,
        "set": set,
    }

    if annotation in basic_types:
        return basic_types[annotation]

    return {"type": "object", "description": "Parameter of type " + str(annotation)}

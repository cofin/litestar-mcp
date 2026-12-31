"""Helpers for Litestar handler argument advertisement."""

import contextlib
import inspect
import logging
import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Union, cast, get_args, get_origin, get_type_hints

from litestar.connection import ASGIConnection
from litestar.di import Dependency as DiDependency
from litestar.di import NamedDependency
from litestar.enums import ParamType
from litestar.exceptions import ImproperlyConfiguredException
from litestar.params import (
    FromPath,
    FromQuery,
    JSONBody,
    KwargDefinition,
    ParameterKwarg,
    QueryParameter,
)
from litestar.types import Empty

from litestar_mcp._compat import (
    DEPENDENCY_KWARG_TYPES,
    PROVIDER_CLASSES,
    RESERVED_KWARGS,
    find_owning_app,
    get_handler_body_field,
    resolve_handler_dependencies,
    unwrap_provider_callable,
)
from litestar_mcp.core.typing import DISHKA_INSTALLED, DishkaDependencyKey
from litestar_mcp.utils import get_handler_function, strip_docstring_sections

if TYPE_CHECKING:
    from collections.abc import Callable

    from litestar.handlers import BaseRouteHandler

__all__ = (
    "AdvertisedHandlerParameter",
    "DIParameterSpec",
    "advertise_parameter",
    "ensure_named_dependency",
    "extract_advertised_handler_arguments",
    "extract_di_parameter",
    "get_advertised_handler_parameters",
    "get_typed_tool_parameters",
    "has_dishka_parameters",
    "has_elicitation_marker",
    "iter_dependency_input_parameters",
    "normalize_synthesized_handler_signature",
    "parameter_aliases",
    "resolve_tool_argument_aliases",
    "strip_docstring_sections",
)

_logger = logging.getLogger(__name__)

_EXECUTION_CONTEXT_PARAMS = {"resolved_user", "user_claims"}
_ADVERTISED_RESERVED_KWARGS = set(RESERVED_KWARGS) - {"data"}
_GENERIC_INJECT_MARKER_NAMES = frozenset(
    {
        "Inject",
        "_Inject",
        "Injected",
        "Marker",
        "Closing",
    }
)
_GENERIC_DI_MODULE_PREFIXES = (
    "wireup",
    "aioinject",
    "dependency_injector",
    "svcs",
    "that_depends",
    "fast_depends",
    "lagom",
    "punq",
)


@dataclass(frozen=True, slots=True)
class DIParameterSpec:
    """Metadata describing a Dependency Injection parameter on a tool or prompt callable."""

    name: "str"
    """Python parameter name on the target callable."""
    type_hint: "Any"
    """Unwrapped type annotation for the dependency parameter."""
    source_kind: "str"
    """DI provider kind (`"litestar"`, `"callable"`, `"dishka"`, or `"container"`)."""
    component: "str" = ""
    """Optional Dishka component name when `source_kind == "dishka"`."""
    provider: "Any | None" = None
    """Explicit provider object or marker associated with the parameter."""
    default: "Any" = inspect.Parameter.empty
    """Fallback default value when the container or provider does not supply one."""


def extract_di_parameter(
    name: "str",
    annotation: "Any",
    *,
    default: "Any" = inspect.Parameter.empty,
    explicit_dependencies: "Mapping[str, Any] | None" = None,
) -> "DIParameterSpec | None":
    """Inspect a parameter's annotation, default, and explicit dependencies for DI metadata."""
    inner_type, metas = _unwrap_all_annotated_metadata(annotation)

    if explicit_dependencies and name in explicit_dependencies:
        return DIParameterSpec(
            name=name,
            type_hint=inner_type,
            source_kind="litestar",
            provider=explicit_dependencies[name],
            default=default,
        )

    candidates = [*metas]
    if default is not inspect.Parameter.empty:
        candidates.append(default)

    for marker in candidates:
        if getattr(marker, "__mcp_elicitation_marker__", False) is True:
            continue
        if isinstance(marker, (*DEPENDENCY_KWARG_TYPES, DiDependency)):
            marker_default = getattr(marker, "default", Empty)
            effective_default = marker_default if marker_default is not Empty else default
            if effective_default is marker:
                effective_default = inspect.Parameter.empty
            return DIParameterSpec(
                name=name,
                type_hint=inner_type,
                source_kind="litestar",
                default=effective_default,
            )
        if (
            (PROVIDER_CLASSES and isinstance(marker, PROVIDER_CLASSES))
            or callable(getattr(marker, "fn", None))
            or callable(getattr(marker, "dependency", None))
        ):
            effective_default = inspect.Parameter.empty if default is marker else default
            return DIParameterSpec(
                name=name,
                type_hint=inner_type,
                source_kind="callable",
                provider=marker,
                default=effective_default,
            )
        if _is_dishka_marker(marker):
            component = getattr(marker, "component", "")
            return DIParameterSpec(
                name=name,
                type_hint=inner_type,
                source_kind="dishka",
                component=component if isinstance(component, str) else "",
                default=default,
            )
        if _is_generic_di_marker(marker):
            effective_default = inspect.Parameter.empty if default is marker else default
            return DIParameterSpec(
                name=name,
                type_hint=inner_type,
                source_kind="container",
                provider=marker,
                default=effective_default,
            )

    return None


def has_dishka_parameters(fn: "Callable[..., Any]") -> "bool":
    """Return whether callable declares any FromDishka / Dishka component parameters."""
    try:
        hints = get_type_hints(fn, include_extras=True)
    except (NameError, TypeError, ValueError):
        hints = _read_raw_annotations(fn)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for pname, param in sig.parameters.items():
        if pname == "self":
            continue
        ann = hints.get(pname, param.annotation)
        spec = extract_di_parameter(pname, ann, default=param.default)
        if spec is not None and spec.source_kind == "dishka":
            return True
    return False


def _is_dishka_marker(marker: "Any") -> "bool":
    marker_type = type(marker)
    type_name = getattr(marker_type, "__name__", "")
    module_name = getattr(marker_type, "__module__", "")
    return type_name in {"_FromComponent", "FromDishka"} or module_name.startswith("dishka")


def _is_generic_di_marker(marker: "Any") -> "bool":
    if getattr(marker, "__inject_marker__", False) is True:
        return True
    marker_type = type(marker)
    type_name = getattr(marker_type, "__name__", "")
    if type_name in _GENERIC_INJECT_MARKER_NAMES:
        return True
    module_name = getattr(marker_type, "__module__", "")
    return any(module_name.startswith(prefix) for prefix in _GENERIC_DI_MODULE_PREFIXES)


def _unwrap_all_annotated_metadata(annotation: "Any") -> "tuple[Any, list[Any]]":
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        if not args:
            return annotation, []
        inner, nested_metas = _unwrap_all_annotated_metadata(args[0])
        return inner, [*nested_metas, *args[1:]]
    if origin in (Union, UnionType):
        non_none = [a for a in get_args(annotation) if a is not type(None)]
        if len(non_none) == 1:
            return _unwrap_all_annotated_metadata(non_none[0])
    return annotation, []


def has_elicitation_marker(annotation: "Any") -> "bool":
    """Return whether `annotation` carries a declarative `Elicit` or `Resolve` marker."""
    _, metas = _unwrap_all_annotated_metadata(annotation)
    return any(getattr(meta, "__mcp_elicitation_marker__", False) is True for meta in metas)


@dataclass(frozen=True, slots=True)
class AdvertisedHandlerParameter:
    """Handler parameter metadata relevant to MCP callers."""

    python_name: "str"
    """Declared Python parameter name on the route handler signature."""
    wire_name: "str"
    """Public wire name advertised in MCP tool and prompt schemas (honoring `Parameter(name=...)`)."""
    annotation: "Any"
    """Resolved type annotation used for schema generation."""
    required: "bool"
    """Whether the caller must supply a value for this parameter."""
    default: "Any" = inspect.Parameter.empty
    """Default value when `required` is `False`, or `inspect.Parameter.empty`."""
    description: "str | None" = None
    """Optional human- or LLM-readable parameter description from `Parameter` or docstring."""


def resolve_tool_argument_aliases(
    tool_args: "Mapping[str, Any]",
    parameters: "Iterable[AdvertisedHandlerParameter]",
    *,
    typed_tool: "bool" = False,
) -> "tuple[dict[str, Any], set[str], dict[str, str]]":
    """Resolve advertised scalar arguments to wire names.

    Returns the resolved ``{wire_name: value}``, every consumed input key, and
    the legacy ``{python_name: wire_name}`` spellings that were present. When
    both spellings are supplied, the wire-name value always wins.
    """
    resolved: dict[str, Any] = {}
    consumed: set[str] = set()
    legacy_aliases: dict[str, str] = {}
    parameters = tuple(parameters)
    wire_names = {parameter.wire_name for parameter in parameters if typed_tool or parameter.python_name != "data"}
    declared_names = wire_names | {parameter.python_name for parameter in parameters} if typed_tool else wire_names

    for parameter in parameters:
        if not typed_tool and parameter.python_name == "data":
            continue
        if typed_tool and parameter.python_name in RESERVED_KWARGS:
            endpoint_name = f"_mcp_param_{parameter.python_name}"
            if endpoint_name not in declared_names and endpoint_name in tool_args:
                resolved[parameter.wire_name] = tool_args[endpoint_name]
                consumed.add(endpoint_name)
                legacy_aliases[endpoint_name] = parameter.wire_name
        if (
            parameter.python_name != parameter.wire_name
            and parameter.python_name not in wire_names
            and parameter.python_name in tool_args
        ):
            resolved[parameter.wire_name] = tool_args[parameter.python_name]
            consumed.add(parameter.python_name)
            legacy_aliases[parameter.python_name] = parameter.wire_name
        if parameter.wire_name in tool_args:
            resolved[parameter.wire_name] = tool_args[parameter.wire_name]
            consumed.add(parameter.wire_name)

    return resolved, consumed, legacy_aliases


_GOOGLE_SECTION_HEADERS = frozenset(
    {
        "Args:",
        "Arguments:",
        "Params:",
        "Parameters:",
        "Keyword Args:",
        "Keyword Arguments:",
        "Other Parameters:",
        "Returns:",
        "Return:",
        "Raises:",
        "Yields:",
        "Yield:",
        "Notes:",
        "Note:",
        "Examples:",
        "Example:",
        "Attributes:",
        "References:",
        "See Also:",
        "Warnings:",
        "Warning:",
        "Todo:",
        "Todos:",
    }
)

_NUMPY_SECTION_TITLES = frozenset(
    {
        "parameters",
        "args",
        "arguments",
        "other parameters",
        "returns",
        "yields",
        "raises",
        "attributes",
        "see also",
        "notes",
        "references",
        "examples",
        "warnings",
    }
)
_SPHINX_PARAM_PREFIXES = (":param ", ":parameter ", ":arg ", ":argument ")
_MIN_SPHINX_HEADER_TOKENS = 2
_MAX_ENCLOSING_CLASS_FRAMES = 4
_GOOGLE_PARAM_RE = re.compile(r"^(\s+)(\w+)(?:\s*\([^)]*\))?\s*:\s*(.*)$")
_NUMPY_UNDERLINE_RE = re.compile(r"^-{3,}\s*$")
_NUMPY_PARAM_HEADER_RE = re.compile(r"^(\w+)(?:\s*:\s*.*)?$")
_IDENT_WORD_RE = re.compile(r"^\w+$")


def _parse_docstring_args(docstring: "str | None") -> "dict[str, str]":
    """Extract parameter descriptions from Google, Sphinx, or NumPy docstrings."""
    if not docstring:
        return {}
    lines = docstring.splitlines()
    in_args = False
    result: dict[str, str] = {}
    current_name: str | None = None
    current_desc: list[str] = []
    param_indent: int | None = None

    for line in lines:
        stripped = line.strip()
        if stripped in ("Args:", "Arguments:", "Params:", "Parameters:", "Keyword Args:", "Keyword Arguments:"):
            in_args = True
            continue
        if not in_args:
            continue
        if stripped and not line[0].isspace():
            break
        if stripped in _GOOGLE_SECTION_HEADERS:
            break

        line_indent = len(line) - len(line.lstrip())
        match = _GOOGLE_PARAM_RE.match(line)
        is_continuation = (
            current_name is not None
            and stripped
            and (match is None or (param_indent is not None and line_indent > param_indent))
        )

        if match and not is_continuation:
            if current_name is not None:
                result[current_name] = " ".join(current_desc).strip()
            current_name = match.group(2)
            current_desc = [match.group(3)] if match.group(3) else []
            if param_indent is None:
                param_indent = line_indent
        elif is_continuation:
            current_desc.append(stripped)
        elif current_name is not None and not stripped:
            pass

    if current_name is not None:
        result[current_name] = " ".join(current_desc).strip()

    _parse_sphinx_docstring_args(lines, result)
    _parse_numpy_docstring_args(docstring, result)
    return result


def _parse_sphinx_docstring_args(lines: "list[str]", result: "dict[str, str]") -> "None":
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith(_SPHINX_PARAM_PREFIXES):
            continue
        header, sep, raw_desc = stripped[1:].partition(":")
        if not sep:
            continue
        tokens = header.split()
        if len(tokens) < _MIN_SPHINX_HEADER_TOKENS:
            continue
        pname = tokens[-1]
        pdesc = raw_desc.strip()
        if _IDENT_WORD_RE.match(pname) and pname not in result and pdesc:
            result[pname] = pdesc


def _parse_numpy_docstring_args(docstring: "str", result: "dict[str, str]") -> "None":
    cleaned_lines = inspect.cleandoc(docstring).splitlines()
    in_numpy_params = False
    numpy_name: str | None = None
    numpy_desc: list[str] = []
    idx = 0
    while idx < len(cleaned_lines):
        sline = cleaned_lines[idx].strip()
        is_section_header = (
            sline.lower() in _NUMPY_SECTION_TITLES
            and idx + 1 < len(cleaned_lines)
            and bool(_NUMPY_UNDERLINE_RE.match(cleaned_lines[idx + 1].strip()))
        )
        if not in_numpy_params:
            if is_section_header and sline.lower() in {"parameters", "other parameters"}:
                in_numpy_params = True
                idx += 2
                continue
            idx += 1
            continue
        if is_section_header:
            break
        raw_line = cleaned_lines[idx]
        if sline and not raw_line[0].isspace():
            if numpy_name is not None and numpy_name not in result and numpy_desc:
                result[numpy_name] = " ".join(numpy_desc).strip()
            header_match = _NUMPY_PARAM_HEADER_RE.match(sline)
            numpy_name = header_match.group(1) if header_match else None
            numpy_desc = []
        elif numpy_name is not None and sline:
            numpy_desc.append(sline)
        idx += 1
    if numpy_name is not None and numpy_name not in result and numpy_desc:
        result[numpy_name] = " ".join(numpy_desc).strip()


def _path_parameter_names(path_parameters: "Mapping[str, Any] | Iterable[str] | None") -> "frozenset[str]":
    if path_parameters is None:
        return frozenset()
    if isinstance(path_parameters, Mapping):
        return frozenset(path_parameters)
    return frozenset(path_parameters)


def advertise_parameter(
    param: "inspect.Parameter",
    *,
    description: "str | None" = None,
) -> "AdvertisedHandlerParameter":
    """Describe a typed tool or dependency provider parameter."""
    default = param.default
    if default is inspect.Parameter.empty:
        _, metas = _unwrap_annotated(param.annotation)
        default = next(
            (meta_default for meta in metas if (meta_default := getattr(meta, "default", Empty)) is not Empty),
            default,
        )
    return AdvertisedHandlerParameter(
        python_name=param.name,
        wire_name=_wire_name_for(param.name, param),
        annotation=param.annotation,
        required=default is inspect.Parameter.empty,
        default=default,
        description=description,
    )


def get_typed_tool_parameters(handler: "BaseRouteHandler") -> "tuple[AdvertisedHandlerParameter, ...] | None":
    """Return the callable parameters registered for a synthesized typed tool."""
    opt = getattr(handler, "opt", None) or {}
    return cast("tuple[AdvertisedHandlerParameter, ...] | None", opt.get("_mcp_typed_tool_parameters"))


def get_advertised_handler_parameters(
    handler: "BaseRouteHandler",
    *,
    path_parameters: "Mapping[str, Any] | Iterable[str] | None" = None,
    dishka_container: "Any | None" = None,
) -> "list[AdvertisedHandlerParameter]":
    """Return handler parameters that MCP callers can supply."""
    path_param_names = _path_parameter_names(path_parameters)
    typed_parameters = get_typed_tool_parameters(handler)
    if typed_parameters is not None:
        provider_parameters = [
            advertise_parameter(param)
            for _, param in iter_dependency_input_parameters(
                handler,
                path_param_names=path_param_names,
                dishka_container=dishka_container,
            )
        ]
        aliases: dict[str, str] = {}
        handler_name = getattr(get_handler_function(handler), "__name__", "<handler>")
        for provider_parameter in provider_parameters:
            _record_alias(aliases, provider_parameter.python_name, provider_parameter.wire_name, handler_name)
        return [*typed_parameters, *provider_parameters]

    try:
        parsed_parameters = handler.parsed_fn_signature.parameters
    except Exception:
        _logger.debug("Failed to read parsed_fn_signature for handler %r", handler, exc_info=True)
        return []

    di_params: set[str] = set()
    with contextlib.suppress(AttributeError, TypeError):
        di_params = {str(key) for key in resolve_handler_dependencies(handler)}

    body_field = get_handler_body_field(handler)
    body_name = getattr(body_field, "name", None) if body_field is not None else "data"
    skipped_names = di_params | set(path_param_names)
    dep_input_params = iter_dependency_input_parameters(
        handler,
        path_param_names=path_param_names,
        dishka_container=dishka_container,
    )
    handler_aliases = {
        python_name: wire_name
        for wire_name, python_name in _parameter_aliases_with_deps(handler, dep_input_params).items()
    }
    fn = get_handler_function(handler)
    doc_descriptions = _parse_docstring_args(getattr(fn, "__doc__", None))

    advertised: list[AdvertisedHandlerParameter] = []
    advertised_inputs: set[tuple[str, str]] = set()
    for name, definition in parsed_parameters.items():
        if name == "self" or name in skipped_names:
            continue
        raw_annotation = getattr(definition, "raw", getattr(definition, "annotation", Any))
        default_value = getattr(definition, "default", inspect.Parameter.empty)
        if name != body_name and name in _ADVERTISED_RESERVED_KWARGS and not _has_litestar_kwarg_marker(raw_annotation):
            continue
        if _is_context_or_connection_type(raw_annotation):
            continue
        if extract_di_parameter(name, raw_annotation, default=default_value) is not None:
            continue
        if has_elicitation_marker(raw_annotation):
            continue
        wire_name = handler_aliases.get(name, name)
        description = doc_descriptions.get(name) or doc_descriptions.get(wire_name)
        advertised.append(
            AdvertisedHandlerParameter(
                python_name=name,
                wire_name=wire_name,
                annotation=raw_annotation,
                required=bool(getattr(definition, "is_required", False)),
                default=default_value,
                description=description or None,
            )
        )
        advertised_inputs.add((name, wire_name))

    for name, param in dep_input_params:
        wire_name = _wire_name_for(name, param)
        if (name, wire_name) in advertised_inputs:
            continue
        description = doc_descriptions.get(name) or doc_descriptions.get(wire_name)
        advertised.append(
            AdvertisedHandlerParameter(
                python_name=name,
                wire_name=wire_name,
                annotation=param.annotation,
                required=param.default is inspect.Parameter.empty,
                default=param.default,
                description=description or None,
            )
        )
        advertised_inputs.add((name, wire_name))
    return advertised


def extract_advertised_handler_arguments(
    handler: "BaseRouteHandler",
    *,
    path_parameters: "Mapping[str, Any] | Iterable[str] | None" = None,
) -> "list[dict[str, Any]]":
    """Return MCP prompt-style argument dicts for a Litestar handler."""
    args: list[dict[str, Any]] = []
    for parameter in get_advertised_handler_parameters(handler, path_parameters=path_parameters):
        arg: dict[str, Any] = {"name": parameter.wire_name}
        if parameter.description:
            arg["description"] = parameter.description
        arg["required"] = parameter.required
        args.append(arg)
    return args


def iter_dependency_input_parameters(
    handler: "BaseRouteHandler",
    *,
    path_param_names: "Iterable[str] | None" = None,
    dishka_container: "Any | None" = None,
) -> "list[tuple[str, inspect.Parameter]]":
    """Walk dependency providers and yield their user-input params."""
    try:
        top_deps = resolve_handler_dependencies(handler)
    except Exception as exc:  # noqa: BLE001
        handler_name = getattr(get_handler_function(handler), "__name__", "<handler>")
        _logger.warning(
            "Failed to resolve dependencies for handler %r; provider params will be omitted from MCP schema: %s",
            handler_name,
            exc,
        )
        return []
    if not top_deps:
        return []

    dep_names: set[str] = {str(key) for key in top_deps}
    path_skip: set[str] = set(path_param_names) if path_param_names else set()
    framework_skip = set(RESERVED_KWARGS) | _EXECUTION_CONTEXT_PARAMS | path_skip
    resolved_dishka = dishka_container if dishka_container is not None else _handler_dishka_container(handler)

    visited: set[int] = set()
    seen_inputs: set[tuple[str, str]] = set()
    collected: list[tuple[str, inspect.Parameter]] = []
    referenced_names = _handler_referenced_parameter_names(handler)
    queue: deque[Any] = deque(top_deps[name] for name in referenced_names if name in top_deps)

    while queue:
        provide = queue.popleft()
        provider_fn = unwrap_provider_callable(provide)
        if provider_fn is None:
            continue
        provider_id = id(provider_fn)
        if provider_id in visited:
            continue
        visited.add(provider_id)
        try:
            provider_sig = inspect.signature(provider_fn)
        except (TypeError, ValueError) as exc:
            _logger.debug(
                "Skipping provider %r: signature introspection failed (%s).",
                getattr(provider_fn, "__name__", repr(provider_fn)),
                exc,
            )
            continue

        try:
            resolved_hints = get_type_hints(provider_fn, include_extras=True)
        except Exception:
            _logger.debug("Failed to resolve type hints for provider %r", provider_fn, exc_info=True)
            resolved_hints = {}

        for pname, param in provider_sig.parameters.items():
            param = _resolve_provider_parameter_annotation(pname, param, resolved_hints)
            if not _should_collect_dependency_parameter(
                pname,
                param,
                framework_skip=framework_skip,
                dep_names=dep_names,
                top_deps=top_deps,
                queue=queue,
            ):
                continue
            if _dishka_can_resolve(resolved_dishka, param.annotation):
                continue
            input_identity = (pname, _wire_name_for(pname, param))
            if input_identity in seen_inputs:
                continue
            seen_inputs.add(input_identity)
            collected.append((pname, param))
    return collected


def parameter_aliases(handler: "BaseRouteHandler") -> "dict[str, str]":
    """Return ``{wire_name: python_name}`` for handler params whose wire name differs."""
    return _parameter_aliases_with_deps(handler, iter_dependency_input_parameters(handler))


def _parameter_aliases_with_deps(
    handler: "BaseRouteHandler",
    dep_input_params: "Iterable[tuple[str, inspect.Parameter]]",
) -> "dict[str, str]":
    try:
        fn: Any = get_handler_function(handler)
    except AttributeError:
        fn = handler

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}

    try:
        parsed_parameters = handler.parsed_fn_signature.parameters
    except Exception:
        _logger.debug("Failed to read parsed_fn_signature while computing aliases for %r", handler, exc_info=True)
        parsed_parameters = {}

    handler_name = getattr(fn, "__name__", "<handler>")
    try:
        resolved_hints = get_type_hints(fn, include_extras=True)
    except Exception:
        _logger.debug("Failed to resolve type hints while computing aliases for %r", handler_name, exc_info=True)
        resolved_hints = {}
    aliases: dict[str, str] = {}
    for python_name, param in sig.parameters.items():
        parsed_parameter = parsed_parameters.get(python_name)
        if parsed_parameter is not None:
            param = param.replace(
                annotation=getattr(parsed_parameter, "raw", getattr(parsed_parameter, "annotation", param.annotation))
            )
        elif python_name in resolved_hints:
            param = param.replace(annotation=resolved_hints[python_name])
        _record_alias(aliases, python_name, _wire_name_for(python_name, param), handler_name)
    for python_name, param in dep_input_params:
        _record_alias(aliases, python_name, _wire_name_for(python_name, param), handler_name)
    return aliases


def _handler_dishka_container(handler: "BaseRouteHandler") -> "Any":
    app = find_owning_app(handler)
    state = getattr(app, "state", None)
    if state is None:
        return None
    return getattr(state, "dishka_container", None)


def _dishka_component(metas: "list[Any]") -> "str":
    for meta in metas:
        component = getattr(meta, "component", None)
        if isinstance(component, str):
            return component
    return ""


def _dishka_dependency_key(annotation: "Any") -> "Any":
    inner, metas = _unwrap_all_annotated_metadata(annotation)
    if inner in {Any, inspect.Parameter.empty} or isinstance(inner, str):
        return None

    if not DISHKA_INSTALLED or DishkaDependencyKey is None:
        return None

    try:
        return DishkaDependencyKey(inner, component=_dishka_component(metas))
    except Exception:
        _logger.debug("Failed to construct DishkaDependencyKey for %r", inner, exc_info=True)
        return None


def _dishka_registry_has_factory(registry: "Any", key: "Any") -> "bool":
    seen: set[int] = set()
    while registry is not None:
        registry_id = id(registry)
        if registry_id in seen:
            break
        seen.add(registry_id)

        get_factory = getattr(registry, "get_factory", None)
        if callable(get_factory):
            try:
                if get_factory(key) is not None:
                    return True
            except Exception:
                _logger.debug("Dishka registry lookup failed for key %r", key, exc_info=True)
                return False
        registry = getattr(registry, "child_registry", None)
    return False


def _dishka_can_resolve(container: "Any", annotation: "Any") -> "bool":
    if container is None:
        return False
    key = _dishka_dependency_key(annotation)
    if key is None:
        return False
    return _dishka_registry_has_factory(getattr(container, "registry", None), key)


def _unwrap_annotated(annotation: "Any") -> "tuple[Any, list[ParameterKwarg]]":
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        inner, nested_metas = _unwrap_annotated(args[0])
        return inner, [*nested_metas, *(m for m in args[1:] if isinstance(m, ParameterKwarg))]
    if get_origin(annotation) in {Union, UnionType}:
        args = get_args(annotation)
        stripped_args: list[Any] = []
        metas: list[ParameterKwarg] = []
        changed = False
        for arg in args:
            stripped, arg_metas = _unwrap_annotated(arg)
            stripped_args.append(stripped)
            metas.extend(arg_metas)
            changed = changed or stripped is not arg or bool(arg_metas)
        if changed and stripped_args:
            return cast("Any", Union)[tuple(stripped_args)], metas
    return annotation, []


def _wire_name_for(python_name: "str", param: "inspect.Parameter") -> "str":
    """Return the query-string key a parameter is read from.

    ``ParameterKwarg`` normalises every spelling into ``.name``: the deprecated
    ``Parameter(query=/header=/cookie=)`` forms each assign both ``.name`` and
    ``.param_type`` in ``__post_init__``. So ``.name`` is the only source that
    needs consulting, gated on the meta declaring a query source.
    """
    _, metas = _unwrap_annotated(param.annotation)
    for meta in metas:
        if meta.param_type in {ParamType.HEADER, ParamType.COOKIE}:
            _logger.debug(
                "Param %r declares a non-query source (%s); skipping it for wire-name resolution.",
                python_name,
                meta.param_type,
            )
            continue
        if meta.name:
            return meta.name
    return python_name


def _handler_referenced_parameter_names(handler: "BaseRouteHandler") -> "tuple[str, ...]":
    """Return non-variadic parameter names declared directly on `handler` in signature order."""
    try:
        original_parameters: Mapping[str, inspect.Parameter] | None = (
            handler.parsed_fn_signature.original_signature.parameters
        )
    except (AttributeError, ImproperlyConfiguredException, NameError, TypeError, ValueError) as exc:
        _logger.debug("Falling back to raw handler signature for dependency discovery: %s", exc)
        original_parameters = None
    if original_parameters is None:
        try:
            raw_fn = handler.fn
            fn = getattr(raw_fn, "value", raw_fn)
            original_parameters = inspect.signature(fn).parameters
        except (AttributeError, ImproperlyConfiguredException, TypeError, ValueError):
            return ()
    return tuple(
        name
        for name, param in original_parameters.items()
        if name not in {"self", "cls"}
        and param.kind not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
    )


def _should_collect_dependency_parameter(
    pname: "str",
    param: "inspect.Parameter",
    *,
    framework_skip: "set[str]",
    dep_names: "set[str]",
    top_deps: "dict[Any, Any]",
    queue: "deque[Any]",
) -> "bool":
    if (
        param.kind in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
        or (pname in framework_skip and not _has_litestar_kwarg_marker(param.annotation))
        or _is_context_or_connection_type(param.annotation)
    ):
        return False
    if pname in dep_names:
        nested = top_deps.get(pname)
        if nested is not None:
            queue.append(nested)
        return False
    di_spec = extract_di_parameter(pname, param.annotation, default=param.default)
    if di_spec is not None:
        nested_by_type = top_deps.get(di_spec.type_hint)
        if nested_by_type is not None:
            queue.append(nested_by_type)
        return False
    return not has_elicitation_marker(param.annotation)


def _resolve_provider_parameter_annotation(
    pname: "str",
    param: "inspect.Parameter",
    resolved_hints: "dict[str, Any]",
) -> "inspect.Parameter":
    if isinstance(param.annotation, str):
        resolved = resolved_hints.get(pname)
        if resolved is not None:
            return param.replace(annotation=resolved)
    return param


def _record_alias(
    aliases: "dict[str, str]",
    python_name: "str",
    wire_name: "str",
    handler_name: "str",
) -> "None":
    if wire_name == python_name:
        return
    existing = aliases.get(wire_name)
    if existing is None:
        aliases[wire_name] = python_name
        return
    if existing == python_name:
        return
    msg = (
        f"Wire-name collision in handler {handler_name!r}: {wire_name!r} maps to both {existing!r} and {python_name!r}"
    )
    raise ValueError(msg)


_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::[^}]*)?\}")


def normalize_synthesized_handler_signature(
    wrapper_fn: "Callable[..., Any]",
    source_fn: "Callable[..., Any] | None" = None,
    *,
    path: "str" = "",
    dependencies: "Mapping[str, Any] | None" = None,
    allow_body: "bool" = True,
) -> "Callable[..., Any]":
    """Annotate plain parameters and preserve source annotations on synthesized route handlers."""
    target = source_fn or wrapper_fn
    try:
        hints = get_type_hints(target, include_extras=True)
    except (AttributeError, NameError, TypeError, ValueError):
        hints = _read_raw_annotations(target)

    try:
        raw_sig = inspect.signature(wrapper_fn)
    except (AttributeError, NameError, TypeError, ValueError):
        return wrapper_fn

    path_param_names = set(_PATH_PARAM_RE.findall(path)) if path else set()
    explicit_deps: dict[str, Any] = dict(dependencies) if isinstance(dependencies, Mapping) else {}
    if not explicit_deps:
        explicit_deps = _capture_class_dependencies()

    new_params: list[inspect.Parameter] = []
    new_annotations = _read_raw_annotations(wrapper_fn)
    changed = False
    if source_fn is not None and source_fn is not wrapper_fn:
        for key, value in _read_raw_annotations(source_fn).items():
            if key not in new_annotations or new_annotations[key] != value:
                new_annotations[key] = value
                changed = True

    for pname, param in raw_sig.parameters.items():
        ann = hints.get(pname, param.annotation)
        if not allow_body and pname == "data":
            renamed_ann = _resolve_bodyless_data_annotation(param, ann, path_param_names, explicit_deps)
            if renamed_ann is not None:
                renamed_kind = (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD
                    if param.kind is inspect.Parameter.POSITIONAL_ONLY
                    else param.kind
                )
                new_params.append(param.replace(name="_mcp_param_data", kind=renamed_kind, annotation=renamed_ann))
                new_annotations.pop("data", None)
                new_annotations["_mcp_param_data"] = renamed_ann
                changed = True
                continue
        wrapped_ann = _resolve_synthesized_parameter_annotation(pname, param, ann, path_param_names, explicit_deps)
        if wrapped_ann is None:
            new_params.append(param)
            continue
        new_params.append(param.replace(annotation=wrapped_ann))
        new_annotations[pname] = wrapped_ann
        changed = True

    if changed:
        wrapper_fn.__annotations__ = new_annotations
        return_ann = new_annotations.get("return", raw_sig.return_annotation)
        setattr(wrapper_fn, "__signature__", raw_sig.replace(parameters=new_params, return_annotation=return_ann))
    return wrapper_fn


def _resolve_bodyless_data_annotation(
    param: "inspect.Parameter",
    ann: "Any",
    path_param_names: "set[str]",
    explicit_deps: "Mapping[str, Any]",
) -> "Any | None":
    if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) or "data" in path_param_names:
        return None
    di_spec = extract_di_parameter("data", ann, default=param.default, explicit_dependencies=explicit_deps)
    if di_spec is not None or _is_context_or_connection_type(ann) or has_elicitation_marker(ann):
        return None
    base_ann = Any if ann is inspect.Parameter.empty or isinstance(ann, str) else ann
    inner_type, metas = _unwrap_all_annotated_metadata(base_ann)
    non_query_param_meta = any(
        isinstance(meta, ParameterKwarg) and meta.param_type in {ParamType.HEADER, ParamType.COOKIE} for meta in metas
    )
    if non_query_param_meta:
        annotated_args = (inner_type, *metas)
        return cast("Any", Annotated)[annotated_args]
    query_meta = next(
        (meta for meta in metas if isinstance(meta, ParameterKwarg) and meta.param_type is ParamType.QUERY),
        None,
    )
    other_metas = [
        meta for meta in metas if not (isinstance(meta, ParameterKwarg) and meta.param_type is ParamType.QUERY)
    ]
    effective_query = (
        replace(query_meta, name=query_meta.name or "data") if query_meta is not None else QueryParameter(name="data")
    )
    annotated_args = (inner_type, *other_metas, effective_query)
    return cast("Any", Annotated)[annotated_args]


def _has_litestar_kwarg_marker(annotation: "Any") -> "bool":
    _, metas = _unwrap_all_annotated_metadata(annotation)
    return any(isinstance(m, (KwargDefinition, DiDependency)) for m in metas)


def _is_context_or_connection_type(annotation: "Any") -> "bool":
    inner, _ = _unwrap_all_annotated_metadata(annotation)
    origin = get_origin(inner)
    if origin in (Union, UnionType):
        non_none = [arg for arg in get_args(inner) if arg is not type(None)]
        if len(non_none) == 1:
            return _is_context_or_connection_type(non_none[0])
        return False
    if isinstance(inner, str):
        return inner in {"ToolContext", "MCPRequestContext"}
    if not isinstance(inner, type):
        return False
    return issubclass(inner, ASGIConnection) or inner.__name__ in {"ToolContext", "MCPRequestContext"}


def _read_raw_annotations(obj: "Any") -> "dict[str, Any]":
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


def _capture_class_dependencies() -> "dict[str, Any]":
    frame = inspect.currentframe()
    caller = None
    try:
        caller = frame.f_back if frame is not None else None
        depth = 0
        while caller is not None and depth < _MAX_ENCLOSING_CLASS_FRAMES:
            f_locals = caller.f_locals
            if "__qualname__" in f_locals and "__module__" in f_locals:
                deps = f_locals.get("dependencies")
                if isinstance(deps, Mapping):
                    return dict(deps)
            caller = caller.f_back
            depth += 1
    finally:
        del caller
        del frame
    return {}


def ensure_named_dependency(annotation: "Any") -> "Any":
    """Wrap ``annotation`` in ``NamedDependency[...]`` unless it already carries a Litestar DI marker."""
    _, metas = _unwrap_all_annotated_metadata(annotation)
    for marker in metas:
        if getattr(marker, "__mcp_elicitation_marker__", False) is True:
            continue
        if isinstance(marker, (*DEPENDENCY_KWARG_TYPES, DiDependency)):
            return annotation
    return cast("Any", NamedDependency)[annotation]


def _resolve_synthesized_parameter_annotation(
    pname: "str",
    param: "inspect.Parameter",
    ann: "Any",
    path_param_names: "set[str]",
    explicit_deps: "Mapping[str, Any]",
) -> "Any | None":
    if (
        pname == "self"
        or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        or (pname in RESERVED_KWARGS and pname != "data")
        or ann is inspect.Parameter.empty
        or isinstance(ann, str)
        or _has_litestar_kwarg_marker(ann)
        or has_elicitation_marker(ann)
    ):
        return None

    di_spec = extract_di_parameter(
        pname,
        ann,
        default=param.default,
        explicit_dependencies=explicit_deps,
    )
    if di_spec is not None:
        return ensure_named_dependency(ann) if di_spec.source_kind == "litestar" else None

    if _is_context_or_connection_type(ann):
        inner, _ = _unwrap_all_annotated_metadata(ann)
        origin = get_origin(inner)
        if origin in (Union, UnionType):
            non_none = [arg for arg in get_args(inner) if arg is not type(None)]
            if len(non_none) == 1:
                inner = non_none[0]
        if inner == "MCPRequestContext" or (isinstance(inner, type) and inner.__name__ == "MCPRequestContext"):
            return ensure_named_dependency(ann)
        return None
    if pname in path_param_names:
        return cast("Any", FromPath)[ann]
    return cast("Any", JSONBody)[ann] if pname == "data" else cast("Any", FromQuery)[ann]

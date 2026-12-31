"""High-level FastMCP-style `MCP` application wrapper around Litestar and `LitestarMCP`."""

import contextlib
import copy
import hashlib
import inspect
import logging
import os
import re
import sys
import urllib.parse
from collections.abc import Mapping
from functools import partial, wraps
from pathlib import Path
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints

import anyio
import msgspec
from litestar import Litestar, Request, Response
from litestar.handlers import get, post
from litestar.openapi.spec import Operation
from litestar.serialization import get_serializer
from litestar.types import Empty, TypeDecodersSequence

from litestar_mcp._compat import HAS_LOGGING_CONFIG, RESERVED_KWARGS, resolve_handler_type_encoders
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.schema_builder import validate_output_schema_arg
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import ToolArgumentError
from litestar_mcp.mcp.config import MCPConfig
from litestar_mcp.mcp.content import (
    MCPBlobResource,
    MCPInputRequiredResult,
    MCPResourceLink,
    MCPToolResult,
    is_content_block,
)
from litestar_mcp.mcp.executor import _is_json_media_type, require_internal_dispatch
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.service import MCP_PROTOCOL_VERSION, MCPRequestContext
from litestar_mcp.mcp.stdio import MCPStdioContext, run_stdio
from litestar_mcp.mcp.ui.a2ui import A2UI_MIME_TYPE, A2UI_URI_SCHEME
from litestar_mcp.utils import classify_resource_uri, clean_icons, clean_meta, clean_title
from litestar_mcp.utils.handler_signature import (
    AdvertisedHandlerParameter,
    _is_context_or_connection_type,
    _parse_docstring_args,
    _read_raw_annotations,
    _unwrap_annotated,
    advertise_parameter,
    ensure_named_dependency,
    extract_di_parameter,
    has_elicitation_marker,
    normalize_synthesized_handler_signature,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import httpx2
    from litestar.background_tasks import BackgroundTask, BackgroundTasks
    from litestar.config.response_cache import CACHE_FOREVER
    from litestar.datastructures import CacheControlHeader, ETag
    from litestar.dto import AbstractDTO
    from litestar.enums import MediaType
    from litestar.exceptions import HTTPException
    from litestar.openapi.datastructures import ResponseSpec
    from litestar.openapi.spec import SecurityRequirement
    from litestar.types import (
        AfterRequestHookHandler,
        AfterResponseHookHandler,
        BeforeRequestHookHandler,
        CacheKeyBuilder,
        ControllerRouterHandler,
        Dependencies,
        EmptyType,
        ExceptionHandlersMap,
        Guard,
        Middleware,
        ResponseCookies,
        ResponseHeaders,
        TypeEncodersMap,
    )
    from litestar.types.callable_types import OperationIDCreator

    from litestar_mcp.mcp.providers import Provider
    from litestar_mcp.mcp.transforms import Transform

__all__ = ("MCP",)

_FULL_TEMPLATE_SEGMENT_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
_SAFE_SEGMENT_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_OPTIONAL_V3_ROUTE_KWARG_NAMES = (
    "handler_class",
    "plugin_configs",
    "upload_file_class",
)
_SUPPORTED_ROUTE_KWARGS = frozenset(inspect.signature(get).parameters)
_ROUTE_HANDLER_KWARG_NAMES = (
    "after_request",
    "after_response",
    "background",
    "before_request",
    "cache",
    "cache_control",
    "cache_key_builder",
    "dependencies",
    "dto",
    "etag",
    "exception_handlers",
    "guards",
    "media_type",
    "middleware",
    "opt",
    "request_class",
    "response_class",
    "response_cookies",
    "response_headers",
    "return_dto",
    "signature_namespace",
    "status_code",
    "sync_to_thread",
    "content_encoding",
    "content_media_type",
    "deprecated",
    "description",
    "include_in_schema",
    "operation_class",
    "operation_id",
    "raises",
    "response_description",
    "responses",
    "security",
    "summary",
    "tags",
    "type_decoders",
    "type_encoders",
)


def _build_standalone_route_kwargs(
    handler_kwargs: "dict[str, Any]",
    *,
    fn: "Callable[..., Any]",
    forced_opt: "dict[str, Any]",
    default_opt: "dict[str, Any] | None" = None,
) -> "dict[str, Any]":
    """Merge user route kwargs with standalone MCP internal route metadata."""
    route_kwargs = dict(handler_kwargs)
    route_kwargs.pop("path", None)
    if route_kwargs.get("sync_to_thread") is None and not inspect.iscoroutinefunction(fn):
        route_kwargs["sync_to_thread"] = False

    user_guards = route_kwargs.pop("guards", None)
    guards: list[Any] = [require_internal_dispatch]
    if user_guards is not None:
        guards.extend(list(user_guards))

    opt = dict(route_kwargs.pop("opt", {}) or {})
    user_opt_keys = set(forced_opt)
    if default_opt is not None:
        user_opt_keys.update(default_opt)
    for key in user_opt_keys:
        if key in route_kwargs:
            opt[key] = route_kwargs.pop(key)

    if default_opt is not None:
        for key, value in default_opt.items():
            opt.setdefault(key, value)
    opt.update(forced_opt)

    route_kwargs["guards"] = guards
    route_kwargs["opt"] = opt
    return route_kwargs


def _populate_forced_descriptors(
    forced_opt: "dict[str, Any]",
    *,
    title_key: "str",
    icons_key: "str",
    meta_key: "str",
    title: "str | None",
    icons: "list[dict[str, Any]] | None",
    meta: "dict[str, Any] | None",
) -> "None":
    """Store normalized non-empty descriptor fields in `forced_opt` without clobbering omitted keys."""
    if title is not None:
        forced_opt[title_key] = title
    if icons is not None:
        forced_opt[icons_key] = copy.deepcopy(icons)
    if meta is not None:
        forced_opt[meta_key] = copy.deepcopy(meta)


def _validate_version(version: "str | None") -> "str | None":
    """Validate and trim an optional standalone primitive version string."""
    if version is None:
        return None
    raw_version: object = version
    if not isinstance(raw_version, str):
        msg = f"version must be a non-empty string, got {type(raw_version).__name__}"
        raise TypeError(msg)
    stripped = raw_version.strip()
    if not stripped:
        msg = "version must be a non-empty string"
        raise ValueError(msg)
    return stripped


def _version_path_slug(version: "str") -> "str":
    """Build a collision-free URL-safe path segment for a normalized version string."""
    sanitized = _SAFE_SEGMENT_CHARS_RE.sub("-", version).strip("-") or "ver"
    digest = hashlib.sha256(version.encode("utf-8")).hexdigest()[:6]
    return f"{sanitized}-{digest}"


def _standalone_internal_path(base_path: "str", *parts: "str") -> "str":
    return "/".join((base_path.rstrip("/"), "internal", *parts))


def _resolve_resource_return_annotation(fn: "Callable[..., Any]") -> "Any":
    """Resolve the return annotation of a standalone resource callable, unwrapping `Annotated`."""
    try:
        hints = get_type_hints(fn, include_extras=True)
        ret = hints.get("return")
    except (AttributeError, NameError, TypeError, ValueError):
        ret = None
    if ret is None:
        ret = (getattr(fn, "__annotations__", None) or {}).get("return")
    while get_origin(ret) is Annotated:
        args = get_args(ret)
        if not args:
            break
        ret = args[0]
    return ret


def _default_resource_mime_type_for_callable(fn: "Callable[..., Any]") -> "str | None":
    """Return `"application/octet-stream"` when `fn` declares a `bytes` or `bytearray` return annotation."""
    ret = _resolve_resource_return_annotation(fn)
    if ret in (bytes, bytearray):
        return "application/octet-stream"
    if isinstance(ret, str) and ret.strip() in {"bytes", "bytearray"}:
        return "application/octet-stream"
    return None


def _normalize_resource_path_segment(seg: "str", uri: "str") -> "str":
    """Keep clean `{var}` and `[A-Za-z0-9._-]` segments intact and sanitize unsafe or reserved segments."""
    if _FULL_TEMPLATE_SEGMENT_RE.fullmatch(seg):
        var_name = seg[1:-1]
        if var_name not in RESERVED_KWARGS:
            return f"{{{var_name}:str}}"
        digest = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]
        return f"{var_name}-{digest}"
    if "{" in seg or "}" in seg or _SAFE_SEGMENT_CHARS_RE.search(seg):
        cleaned = _SAFE_SEGMENT_CHARS_RE.sub("-", seg.replace("{", "").replace("}", "")).strip("-") or "segment"
        digest = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]
        return f"{cleaned}-{digest}"
    return seg


def _standalone_resource_internal_path(
    base_path: "str",
    uri: "str",
    resource_name: "str",
    *,
    version: "str | None" = None,
) -> "str":
    """Build a collision-free internal Litestar route path for a standalone MCP resource."""
    parsed = urllib.parse.urlparse(uri)
    raw_parts = [parsed.scheme] if parsed.scheme else []
    raw_parts.extend((parsed.netloc, parsed.path))
    segments = [_normalize_resource_path_segment(seg, uri) for part in raw_parts for seg in part.split("/") if seg]
    if not segments:
        segments = [_normalize_resource_path_segment(resource_name, uri)]
    needs_scheme_digest = not parsed.scheme
    needs_qf_digest = bool(parsed.params or parsed.query or parsed.fragment)
    if needs_scheme_digest or needs_qf_digest:
        digest = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]
        if needs_scheme_digest:
            segments.append(f"u-{digest}")
        if needs_qf_digest:
            segments.append(f"qf-{digest}")
    if version is not None:
        return _standalone_internal_path(base_path, "resources", "v", _version_path_slug(version), *segments)
    return _standalone_internal_path(base_path, "resources", *segments)


def _collect_route_handler_kwargs(values: "dict[str, Any]") -> "dict[str, Any]":
    """Collect Litestar route-handler kwargs from a standalone decorator frame."""
    route_kwargs = {key: values[key] for key in _ROUTE_HANDLER_KWARG_NAMES}
    for key in _OPTIONAL_V3_ROUTE_KWARG_NAMES:
        val = values.get(key, Empty)
        if key in _SUPPORTED_ROUTE_KWARGS and val is not Empty:
            route_kwargs[key] = val
    route_name = values["route_name"]
    if route_name is not None:
        route_kwargs["name"] = route_name
    route_kwargs.update(values["kwargs"])
    return route_kwargs


def _convert_kwargs_to_flags(kwargs: "dict[str, Any]") -> "list[str]":
    """Convert Python keyword arguments to Litestar CLI run flags."""
    flags = []
    mapping = {
        "host": "--host",
        "port": "--port",
        "reload": "--reload",
        "reload_dirs": "--reload-dir",
        "reload_includes": "--reload-include",
        "reload_excludes": "--reload-exclude",
        "workers": "--web-concurrency",
        "fd": "--fd",
        "uds": "--uds",
        "debug": "--debug",
        "pdb": "--pdb",
        "ssl_certfile": "--ssl-certfile",
        "ssl_keyfile": "--ssl-keyfile",
        "create_self_signed_cert": "--create-self-signed-cert",
    }

    for key, value in kwargs.items():
        if key not in mapping:
            continue

        flag = mapping[key]

        if isinstance(value, bool):
            if value:
                flags.append(flag)
        elif isinstance(value, (list, tuple)):
            for item in value:
                flags.extend([flag, str(item)])
        elif value is not None:
            flags.extend([flag, str(value)])

    return flags


def _resolve_litestar_app_env(app: "Litestar") -> "str | None":
    """Attempt to resolve the import path for the Litestar application.

    This inspects the call stack to find where the application is defined
    and matches it against the module globals to find its variable name.
    """
    if os.getenv("LITESTAR_APP"):
        return os.getenv("LITESTAR_APP")

    frame = inspect.currentframe()
    caller_frame = None
    try:
        while frame:
            module = inspect.getmodule(frame)
            if module and "litestar_mcp" not in module.__name__:
                caller_frame = frame
                break
            frame = frame.f_back

        if not caller_frame:
            return None

        caller_globals = caller_frame.f_globals
        caller_module = inspect.getmodule(caller_frame)
        if not caller_module:
            return None

        app_var_name = None
        for name, val in caller_globals.items():
            if val is app:
                app_var_name = name
                break
    finally:
        del frame
        del caller_frame

    if not app_var_name:
        return None

    module_name = caller_module.__name__
    if module_name == "__main__" and hasattr(caller_module, "__file__") and caller_module.__file__:
        file_path = Path(caller_module.__file__).resolve()
        for path_str in sys.path:
            if not path_str:
                continue
            path = Path(path_str).resolve()
            if file_path.is_relative_to(path):
                rel_path = file_path.relative_to(path)
                module_name = ".".join(rel_path.with_suffix("").parts)
                break
        else:
            module_name = file_path.stem

    return f"{module_name}:{app_var_name}"


def _merge_type_encoders(app_encoders: "Any", route_encoders: "Any") -> "TypeEncodersMap | None":
    """Merge standalone application and route `type_encoders` with route precedence."""
    merged: dict[Any, Callable[[Any], Any]] = {}
    if isinstance(app_encoders, Mapping):
        merged.update(app_encoders)
    if isinstance(route_encoders, Mapping):
        merged.update(route_encoders)
    return merged or None


def _make_type_encoders_resolver(
    app_encoders: "Any",
    route_encoders: "Any",
) -> "tuple[TypeEncodersMap | None, list[Any], Callable[[], TypeEncodersMap | None]]":
    """Build `(fallback_encoders, handler_ref, resolver)` for standalone synthesized routes."""
    fallback_encoders = _merge_type_encoders(app_encoders, route_encoders)
    handler_ref: list[Any] = []

    def _resolve_encoders() -> "TypeEncodersMap | None":
        if handler_ref:
            with contextlib.suppress(Exception):
                resolved = resolve_handler_type_encoders(handler_ref[0])
                if resolved:
                    return resolved
        return fallback_encoders

    return fallback_encoders, handler_ref, _resolve_encoders


class _StandaloneToolSpec(msgspec.Struct, frozen=True):
    """Compiled signature metadata for a standalone `@mcp.tool` callable."""

    signature: "inspect.Signature"
    annotations: "dict[str, Any]"
    tool_parameters: "tuple[AdvertisedHandlerParameter, ...]"
    param_annotations: "dict[str, Any]"
    metadata_defaults: "dict[str, Any]"
    injected_endpoint_names: "frozenset[str]"
    request_param_names: "frozenset[str]"
    tool_context_param_names: "frozenset[str]"
    mcp_context_param_names: "frozenset[str]"
    elicitation_param_names: "frozenset[str]"
    elicitation_defaults: "dict[str, Any]"
    has_var_keyword: "bool"


_logger = logging.getLogger(__name__)


def _unwrap_optional_annotation(annotation: "Any") -> "Any":
    unwrapped, _ = _unwrap_annotated(annotation)
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        non_none = [arg for arg in get_args(unwrapped) if arg is not type(None)]
        if len(non_none) == 1:
            return _unwrap_optional_annotation(non_none[0])
    return unwrapped


def _advertise_standalone_parameter(
    param: "inspect.Parameter",
    ann: "Any",
    doc_descriptions: "Mapping[str, str]",
    wire_names: "set[str]",
    tool_name: "str",
) -> "AdvertisedHandlerParameter":
    """Build and deduplicate the advertised parameter entry for a standalone tool input."""
    typed_param = param.replace(annotation=ann)
    advertised = advertise_parameter(typed_param, description=doc_descriptions.get(param.name))
    if advertised.description is None and (wire_desc := doc_descriptions.get(advertised.wire_name)):
        advertised = advertise_parameter(typed_param, description=wire_desc)
    if advertised.wire_name in wire_names:
        msg = f"Wire-name collision in tool {tool_name!r}: {advertised.wire_name!r}"
        raise ValueError(msg)
    wire_names.add(advertised.wire_name)
    return advertised


def _read_tool_type_hints(fn: "Callable[..., Any]") -> "dict[str, Any]":
    """Resolve type hints with extras, falling back to raw annotations on forward-reference failure."""
    try:
        return get_type_hints(fn, include_extras=True)
    except Exception:
        _logger.debug("Failed to resolve type hints for %r; falling back to raw annotations", fn, exc_info=True)
        return _read_raw_annotations(fn)


def _classify_standalone_context_param(pname: "str", ann: "Any", unwrapped_ann: "Any") -> "str | None":
    """Return the standalone context bucket (`tool_context`, `mcp_context`, `request`, or `endpoint`) if applicable."""
    if unwrapped_ann is ToolContext or getattr(unwrapped_ann, "__name__", None) == "ToolContext":
        return "tool_context"
    if unwrapped_ann is MCPRequestContext or getattr(unwrapped_ann, "__name__", None) == "MCPRequestContext":
        return "mcp_context"
    if _is_context_or_connection_type(ann):
        return "request" if (pname == "request" or unwrapped_ann is Request) else "endpoint"
    return None


def _inspect_standalone_tool_signature(
    fn: "Callable[..., Any]",
    *,
    tool_name: "str",
    dependencies: "Mapping[str, Any] | None",
) -> "_StandaloneToolSpec":
    """Partition a standalone tool signature into Litestar DI, context, and JSON-body parameters."""
    hints = _read_tool_type_hints(fn)
    doc_descriptions = _parse_docstring_args(getattr(fn, "__doc__", None))
    explicit_deps = dependencies or {}
    endpoint_params: list[inspect.Parameter] = []
    endpoint_annotations: dict[str, Any] = {}
    tool_parameters: list[AdvertisedHandlerParameter] = []
    param_annotations: dict[str, Any] = {}
    metadata_defaults: dict[str, Any] = {}
    wire_names: set[str] = set()
    injected_endpoint_names: set[str] = set()
    context_buckets: dict[str, set[str]] = {"request": set(), "tool_context": set(), "mcp_context": set()}
    elicitation_param_names: set[str] = set()
    elicitation_defaults: dict[str, Any] = {}
    has_var_keyword = False

    def _keep_injected(pname: "str", default: "Any", endpoint_ann: "Any") -> "None":
        endpoint_params.append(
            inspect.Parameter(name=pname, kind=inspect.Parameter.KEYWORD_ONLY, default=default, annotation=endpoint_ann)
        )
        endpoint_annotations[pname] = endpoint_ann
        injected_endpoint_names.add(pname)

    for pname, param in inspect.signature(fn).parameters.items():
        if pname == "self" or param.kind is inspect.Parameter.VAR_POSITIONAL:
            continue
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            has_var_keyword = True
            continue
        ann = Any if (raw_ann := hints.get(pname, param.annotation)) is inspect.Parameter.empty else raw_ann
        unwrapped_ann = _unwrap_optional_annotation(ann)
        if has_elicitation_marker(ann):
            elicitation_param_names.add(pname)
            if param.default is not inspect.Parameter.empty:
                elicitation_defaults[pname] = param.default
        elif (
            di_spec := extract_di_parameter(pname, ann, default=param.default, explicit_dependencies=explicit_deps)
        ) is not None:
            _keep_injected(
                pname,
                di_spec.default,
                ensure_named_dependency(ann) if di_spec.source_kind == "litestar" else ann,
            )
        elif (context_bucket := _classify_standalone_context_param(pname, ann, unwrapped_ann)) is not None:
            if context_bucket == "endpoint":
                _keep_injected(pname, param.default, ann)
            else:
                context_buckets[context_bucket].add(pname)
        else:
            advertised = _advertise_standalone_parameter(param, ann, doc_descriptions, wire_names, tool_name)
            tool_parameters.append(advertised)
            param_annotations[pname] = ann
            if param.default is inspect.Parameter.empty and not advertised.required:
                metadata_defaults[pname] = advertised.default

    endpoint_params.append(inspect.Parameter(name="request", kind=inspect.Parameter.KEYWORD_ONLY, annotation=Request))
    ret_ann = hints.get("return", Any)
    endpoint_annotations.update({"request": Request, "return": ret_ann})
    return _StandaloneToolSpec(
        signature=inspect.Signature(parameters=endpoint_params, return_annotation=ret_ann),
        annotations=endpoint_annotations,
        tool_parameters=tuple(tool_parameters),
        param_annotations=param_annotations,
        metadata_defaults=metadata_defaults,
        injected_endpoint_names=frozenset(injected_endpoint_names),
        request_param_names=frozenset(context_buckets["request"]),
        tool_context_param_names=frozenset(context_buckets["tool_context"]),
        mcp_context_param_names=frozenset(context_buckets["mcp_context"]),
        elicitation_param_names=frozenset(elicitation_param_names),
        elicitation_defaults=elicitation_defaults,
        has_var_keyword=has_var_keyword,
    )


def _inject_standalone_context_kwargs(
    spec: "_StandaloneToolSpec",
    req: "Any",
    call_kwargs: "dict[str, Any]",
) -> "None":
    """Populate `Request`, `ToolContext`, `MCPRequestContext`, and elicitation kwargs for a standalone tool."""
    for pname in spec.request_param_names:
        call_kwargs[pname] = req
    if spec.tool_context_param_names:
        tool_ctx = ToolContext.from_connection(req) if req is not None else ToolContext()
        for pname in spec.tool_context_param_names:
            call_kwargs[pname] = tool_ctx
    if spec.mcp_context_param_names:
        mcp_ctx = MCPRequestContext.from_request(req)
        for pname in spec.mcp_context_param_names:
            call_kwargs[pname] = mcp_ctx
    if spec.elicitation_param_names:
        _inject_standalone_elicitation_kwargs(spec, req, call_kwargs)


def _inject_standalone_elicitation_kwargs(
    spec: "_StandaloneToolSpec",
    req: "Any",
    call_kwargs: "dict[str, Any]",
) -> "None":
    """Populate declarative elicitation kwargs from request scope state or defaults."""
    mcp_ctx = MCPRequestContext.from_request(req)
    values = getattr(mcp_ctx, "_elicitation_values", None) if mcp_ctx is not None else None
    for pname in spec.elicitation_param_names:
        if isinstance(values, Mapping) and pname in values:
            call_kwargs[pname] = values[pname]
        elif pname in spec.elicitation_defaults:
            call_kwargs[pname] = spec.elicitation_defaults[pname]
        else:
            msg = f"Elicited parameter {pname!r} was not resolved before tool execution"
            raise RuntimeError(msg)


async def _decode_standalone_tool_kwargs(
    spec: "_StandaloneToolSpec",
    req: "Any",
    kwargs: "dict[str, Any]",
) -> "dict[str, Any]":
    """Decode and convert JSON-body arguments alongside injected Litestar parameters."""
    call_kwargs: dict[str, Any] = {name: kwargs.pop(name) for name in spec.injected_endpoint_names if name in kwargs}
    raw_args = copy.deepcopy(spec.metadata_defaults) if spec.metadata_defaults else {}
    if req is not None:
        raw_body = await req.body()
        if raw_body:
            decoded = decode_json(raw_body)
            if isinstance(decoded, Mapping):
                raw_args.update(decoded)
    raw_args.update(kwargs)

    forbidden_names = (
        spec.injected_endpoint_names
        | spec.request_param_names
        | spec.tool_context_param_names
        | spec.mcp_context_param_names
        | spec.elicitation_param_names
    )
    forbidden = [name for name in raw_args if name in forbidden_names]
    if forbidden:
        msg = f"Failed to validate arguments: unexpected injected parameter(s): {', '.join(sorted(forbidden))}"
        raise ToolArgumentError(msg)
    if not spec.has_var_keyword:
        unknown = [name for name in raw_args if name not in spec.param_annotations]
        if unknown:
            msg = f"Failed to validate arguments: unexpected argument(s): {', '.join(sorted(unknown))}"
            raise ToolArgumentError(msg)

    for pname, value in raw_args.items():
        target_ann = spec.param_annotations.get(pname)
        if target_ann is None:
            call_kwargs[pname] = value
            continue
        try:
            call_kwargs[pname] = msgspec.convert(value, target_ann, strict=False)
        except (msgspec.ValidationError, msgspec.DecodeError) as exc:
            msg = f"Failed to validate arguments: {exc}"
            raise ToolArgumentError(msg) from exc
        except TypeError:
            call_kwargs[pname] = value

    _inject_standalone_context_kwargs(spec, req, call_kwargs)
    return call_kwargs


def _build_standalone_tool_endpoint(
    fn: "Callable[..., Any]",
    *,
    tool_name: "str",
    responder: "Callable[[Any], Any]",
    dependencies: "Mapping[str, Any] | None",
    sync_to_thread: "bool",
) -> "tuple[Callable[..., Any], tuple[AdvertisedHandlerParameter, ...]]":
    """Wrap a standalone `@mcp.tool` callable using JSON-body argument dispatch."""
    spec = _inspect_standalone_tool_signature(fn, tool_name=tool_name, dependencies=dependencies)
    is_coro = inspect.iscoroutinefunction(fn)

    @wraps(fn)
    async def _standalone_tool_endpoint(**kwargs: "Any") -> "Any":
        req = kwargs.pop("request", None)
        call_kwargs = await _decode_standalone_tool_kwargs(spec, req, kwargs)
        if is_coro:
            res = await fn(**call_kwargs)
        elif sync_to_thread:
            res = await anyio.to_thread.run_sync(partial(fn, **call_kwargs))
        else:
            res = fn(**call_kwargs)
        if inspect.iscoroutine(res):
            res = await res
        return responder(res)

    _standalone_tool_endpoint.__annotations__ = spec.annotations
    setattr(_standalone_tool_endpoint, "__signature__", spec.signature)
    return _standalone_tool_endpoint, spec.tool_parameters


def _wrap_standalone_response(
    fn: "Callable[..., Any]",
    *,
    responder: "Callable[[Any], Any]",
    path: "str" = "",
    dependencies: "Mapping[str, Any] | None" = None,
    allow_body: "bool" = True,
) -> "Callable[..., Any]":
    """Wrap a standalone handler with `responder` and normalize its Litestar signature."""
    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapped(*args: "Any", **kwargs: "Any") -> "Any":
            if not allow_body and "_mcp_param_data" in kwargs:
                kwargs["data"] = kwargs.pop("_mcp_param_data")
            return responder(await fn(*args, **kwargs))

        return normalize_synthesized_handler_signature(
            async_wrapped,
            fn,
            path=path,
            dependencies=dependencies,
            allow_body=allow_body,
        )

    @wraps(fn)
    def sync_wrapped(*args: "Any", **kwargs: "Any") -> "Any":
        if not allow_body and "_mcp_param_data" in kwargs:
            kwargs["data"] = kwargs.pop("_mcp_param_data")
        return responder(fn(*args, **kwargs))

    return normalize_synthesized_handler_signature(
        sync_wrapped,
        fn,
        path=path,
        dependencies=dependencies,
        allow_body=allow_body,
    )


def _to_json_response(res: "Any", *, type_encoders: "TypeEncodersMap | None" = None) -> "Any":
    """Return `res` as a JSON response or untouched MCP helper while honoring `type_encoders`.

    MCP content helpers pass through untouched so the internal executor pipeline
    can inspect them directly. Native primitives (`str`, `bytes`, `bytearray`,
    `None`) consult `type_encoders` by MRO before pre-encoding because `msgspec`
    serializes native primitives without invoking `enc_hook`.
    """
    if isinstance(res, (Response, MCPToolResult, MCPBlobResource, MCPResourceLink, MCPInputRequiredResult)):
        return res
    if (
        isinstance(res, (list, tuple))
        and res
        and all(isinstance(item, (MCPBlobResource, MCPResourceLink)) or is_content_block(item) for item in res)
    ):
        return list(res)
    if res is None or isinstance(res, (str, bytes, bytearray)):
        if type_encoders:
            for base in type(res).__mro__[:-1]:
                encoder = type_encoders.get(base)
                if encoder is not None and encoder is not base:
                    res = encoder(res)
                    break
        if res is None or isinstance(res, (str, bytes, bytearray)):
            serializer = get_serializer(type_encoders) if type_encoders else None
            return Response(content=encode_json(res, serializer=serializer), media_type="application/json")
    return Response(content=res, media_type="application/json", type_encoders=type_encoders)


def _to_resource_response(res: "Any", *, media_type: "str | None" = None) -> "Response[Any]":
    """Convert a standalone resource return value into a Litestar Response without JSON-quoting raw text or bytes."""
    if isinstance(res, Response):
        return res
    if isinstance(res, (bytes, bytearray)):
        return Response(content=bytes(res), media_type=media_type or "application/octet-stream")
    if isinstance(res, str):
        return Response(content=res, media_type=media_type or "text/plain")
    if res is None:
        return Response(content=b"", media_type=media_type or "text/plain")
    target_media_type = media_type if media_type and _is_json_media_type(media_type) else "application/json"
    return Response(content=res, media_type=target_media_type)


class MCP:
    """A class that simplifies Model Context Protocol application setup.

    This provides decorators and programmatic server execution for standalone
    applications.
    """

    config: MCPConfig
    """Active `MCPConfig` instance governing the standalone MCP application."""
    plugin: LitestarMCP
    """Underlying `LitestarMCP` plugin registered on the Litestar application."""

    def __init__(
        self,
        name: "str",
        *,
        instructions: "str | None" = None,
        config: "MCPConfig | None" = None,
        plugins: "list[Any] | None" = None,
        route_handlers: "list[ControllerRouterHandler] | None" = None,
        **kwargs: "Any",
    ) -> "None":
        resolved_plugins = list(plugins) if plugins else []
        found_plugin: LitestarMCP | None = None
        for p in resolved_plugins:
            if isinstance(p, LitestarMCP):
                found_plugin = p
                break

        if found_plugin is None:
            self.config = config or MCPConfig()
            self.config.name = name
            if instructions is not None:
                self.config.instructions = instructions
            found_plugin = LitestarMCP(config=self.config)
            resolved_plugins.append(found_plugin)
        else:
            self.config = found_plugin.config
            self.config.name = name
            if instructions is not None:
                self.config.instructions = instructions

        self.plugin: LitestarMCP = found_plugin

        self._route_handlers = list(route_handlers) if route_handlers else []
        self._plugins = resolved_plugins
        self._kwargs = kwargs
        self._app: Litestar | None = None

    @property
    def app(self) -> "Litestar":
        """Get the Litestar application instance.

        This lazily instantiates the Litestar app upon first access,
        ensuring all dynamically registered handlers are captured.
        """
        if self._app is None:
            app_kwargs = dict(self._kwargs)
            if not HAS_LOGGING_CONFIG and app_kwargs.get("logging_config") is None:
                app_kwargs.pop("logging_config", None)
            self._app = Litestar(
                route_handlers=self._route_handlers,
                plugins=self._plugins,
                **app_kwargs,
            )
        return self._app

    def tool(
        self,
        name: "str | None" = None,
        *,
        after_request: "AfterRequestHookHandler | None" = None,
        after_response: "AfterResponseHookHandler | None" = None,
        background: "BackgroundTask | BackgroundTasks | None" = None,
        before_request: "BeforeRequestHookHandler | None" = None,
        cache: "bool | int | type[CACHE_FOREVER]" = False,
        cache_control: "CacheControlHeader | None" = None,
        cache_key_builder: "CacheKeyBuilder | None" = None,
        dependencies: "Dependencies | None" = None,
        dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        etag: "ETag | None" = None,
        exception_handlers: "ExceptionHandlersMap | None" = None,
        guards: "Sequence[Guard] | None" = None,
        media_type: "MediaType | str | None" = None,
        middleware: "Sequence[Middleware] | None" = None,
        route_name: "str | None" = None,
        opt: "Mapping[str, Any] | None" = None,
        request_class: "type[Request[Any, Any, Any]] | None" = None,
        response_class: "type[Response[Any]] | None" = None,
        response_cookies: "ResponseCookies | None" = None,
        response_headers: "ResponseHeaders | None" = None,
        return_dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        signature_namespace: "Mapping[str, Any] | None" = None,
        status_code: "int | None" = None,
        sync_to_thread: "bool | None" = None,
        content_encoding: "str | None" = None,
        content_media_type: "str | None" = None,
        deprecated: "bool" = False,
        description: "str | None" = None,
        include_in_schema: "bool | EmptyType" = Empty,
        operation_class: "type[Operation]" = Operation,
        operation_id: "str | OperationIDCreator | None" = None,
        raises: "Sequence[type[HTTPException]] | None" = None,
        response_description: "str | None" = None,
        responses: "Mapping[int, ResponseSpec] | None" = None,
        security: "Sequence[SecurityRequirement] | None" = None,
        summary: "str | None" = None,
        tags: "Sequence[str] | None" = None,
        type_decoders: "TypeDecodersSequence | None" = None,
        type_encoders: "TypeEncodersMap | None" = None,
        handler_class: "Any" = Empty,
        plugin_configs: "Any" = Empty,
        upload_file_class: "Any" = Empty,
        output_schema: "dict[str, Any] | bool | None" = None,
        title: "str | None" = None,
        icons: "Sequence[dict[str, Any]] | None" = None,
        meta: "Mapping[str, Any] | None" = None,
        version: "str | None" = None,
        **kwargs: "Any",
    ) -> "Callable[[Callable[..., Any]], Callable[..., Any]]":
        """Decorator to register a function as an MCP tool.

        This dynamically wraps the function inside a Litestar route handler
        and registers it to the plugin. Additional keyword arguments are
        passed through to Litestar's `post()` route decorator.
        """
        route_kwargs = _collect_route_handler_kwargs(locals())
        validated_output = validate_output_schema_arg(output_schema)
        cleaned_title = clean_title(title)
        cleaned_icons = clean_icons(icons)
        cleaned_meta = clean_meta(meta)
        cleaned_version = _validate_version(version)

        def decorator(fn: "Callable[..., Any]") -> "Callable[..., Any]":
            tool_name = name or fn.__name__
            path = (
                _standalone_internal_path(
                    self.config.base_path,
                    "tools",
                    "v",
                    _version_path_slug(cleaned_version),
                    tool_name,
                )
                if cleaned_version is not None
                else _standalone_internal_path(self.config.base_path, "tools", tool_name)
            )
            opt_keys = self.config.opt_keys
            forced_opt: dict[str, Any] = {opt_keys.tool: tool_name, "_mcp_synthesized_tool": True}
            if validated_output is not None:
                forced_opt[opt_keys.output_schema] = (
                    validated_output if isinstance(validated_output, bool) else copy.deepcopy(validated_output)
                )
            if cleaned_version is not None:
                forced_opt[opt_keys.for_field("version", "tool")] = cleaned_version
            _populate_forced_descriptors(
                forced_opt,
                title_key=opt_keys.tool_title,
                icons_key=opt_keys.tool_icons,
                meta_key=opt_keys.tool_meta,
                title=cleaned_title,
                icons=cleaned_icons,
                meta=cleaned_meta,
            )

            fallback_encoders, handler_ref, _resolve_encoders = _make_type_encoders_resolver(
                self._kwargs.get("type_encoders"),
                route_kwargs.get("type_encoders"),
            )
            merged_deps: dict[str, Any] = {}
            app_deps = self._kwargs.get("dependencies")
            if isinstance(app_deps, Mapping):
                merged_deps.update(app_deps)
            route_deps = route_kwargs.get("dependencies")
            if isinstance(route_deps, Mapping):
                merged_deps.update(route_deps)
            run_in_thread = bool(route_kwargs.get("sync_to_thread"))
            endpoint, typed_parameters = _build_standalone_tool_endpoint(
                fn,
                tool_name=tool_name,
                responder=lambda res: _to_json_response(res, type_encoders=_resolve_encoders() or fallback_encoders),
                dependencies=merged_deps or None,
                sync_to_thread=run_in_thread,
            )
            forced_opt["_mcp_typed_tool_parameters"] = typed_parameters

            built_kwargs = _build_standalone_route_kwargs(
                route_kwargs,
                fn=fn,
                forced_opt=forced_opt,
                default_opt={opt_keys.description: description or fn.__doc__ or ""},
            )
            built_kwargs.pop("sync_to_thread", None)
            handler = post(path=path, **built_kwargs)(endpoint)
            handler_ref.append(handler)

            self.plugin.register_dynamic_handler(handler)
            return fn

        return decorator

    def resource(
        self,
        uri: "str",
        *,
        name: "str | None" = None,
        mime_type: "str | None" = None,
        after_request: "AfterRequestHookHandler | None" = None,
        after_response: "AfterResponseHookHandler | None" = None,
        background: "BackgroundTask | BackgroundTasks | None" = None,
        before_request: "BeforeRequestHookHandler | None" = None,
        cache: "bool | int | type[CACHE_FOREVER]" = False,
        cache_control: "CacheControlHeader | None" = None,
        cache_key_builder: "CacheKeyBuilder | None" = None,
        dependencies: "Dependencies | None" = None,
        dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        etag: "ETag | None" = None,
        exception_handlers: "ExceptionHandlersMap | None" = None,
        guards: "Sequence[Guard] | None" = None,
        media_type: "MediaType | str | None" = None,
        middleware: "Sequence[Middleware] | None" = None,
        route_name: "str | None" = None,
        opt: "Mapping[str, Any] | None" = None,
        request_class: "type[Request[Any, Any, Any]] | None" = None,
        response_class: "type[Response[Any]] | None" = None,
        response_cookies: "ResponseCookies | None" = None,
        response_headers: "ResponseHeaders | None" = None,
        return_dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        signature_namespace: "Mapping[str, Any] | None" = None,
        status_code: "int | None" = None,
        sync_to_thread: "bool | None" = None,
        content_encoding: "str | None" = None,
        content_media_type: "str | None" = None,
        deprecated: "bool" = False,
        description: "str | None" = None,
        include_in_schema: "bool | EmptyType" = Empty,
        operation_class: "type[Operation]" = Operation,
        operation_id: "str | OperationIDCreator | None" = None,
        raises: "Sequence[type[HTTPException]] | None" = None,
        response_description: "str | None" = None,
        responses: "Mapping[int, ResponseSpec] | None" = None,
        security: "Sequence[SecurityRequirement] | None" = None,
        summary: "str | None" = None,
        tags: "Sequence[str] | None" = None,
        type_decoders: "TypeDecodersSequence | None" = None,
        type_encoders: "TypeEncodersMap | None" = None,
        handler_class: "Any" = Empty,
        plugin_configs: "Any" = Empty,
        upload_file_class: "Any" = Empty,
        title: "str | None" = None,
        icons: "Sequence[dict[str, Any]] | None" = None,
        meta: "Mapping[str, Any] | None" = None,
        version: "str | None" = None,
        **kwargs: "Any",
    ) -> "Callable[[Callable[..., Any]], Callable[..., Any]]":
        """Decorator to register a function as an MCP resource.

        This dynamically wraps the function inside a Litestar route handler
        and registers it to the plugin. Additional keyword arguments are
        passed through to Litestar's `get()` route decorator.
        """
        route_kwargs = _collect_route_handler_kwargs(locals())
        static_uri, template_uri = classify_resource_uri(uri=uri)
        cleaned_title = clean_title(title)
        cleaned_icons = clean_icons(icons)
        cleaned_meta = clean_meta(meta)
        cleaned_version = _validate_version(version)

        def decorator(fn: "Callable[..., Any]") -> "Callable[..., Any]":
            resource_name = name or fn.__name__
            path = _standalone_resource_internal_path(
                self.config.base_path,
                uri,
                resource_name,
                version=cleaned_version,
            )
            opt_keys = self.config.opt_keys
            forced_opt: dict[str, Any] = {opt_keys.resource: resource_name}
            if static_uri is not None:
                forced_opt[opt_keys.resource_uri] = static_uri
            elif template_uri is not None:
                forced_opt[opt_keys.resource_template] = template_uri
            if cleaned_version is not None:
                forced_opt[opt_keys.for_field("version", "resource")] = cleaned_version
            _populate_forced_descriptors(
                forced_opt,
                title_key=opt_keys.resource_title,
                icons_key=opt_keys.resource_icons,
                meta_key=opt_keys.resource_meta,
                title=cleaned_title,
                icons=cleaned_icons,
                meta=cleaned_meta,
            )

            route_media_type = route_kwargs.get("media_type")
            raw_route_mime = getattr(route_media_type, "value", route_media_type)
            if isinstance(mime_type, str) and mime_type:
                configured_mime: str | None = mime_type
            elif isinstance(raw_route_mime, str) and raw_route_mime:
                configured_mime = raw_route_mime
            elif uri.lower().startswith(A2UI_URI_SCHEME):
                configured_mime = A2UI_MIME_TYPE
            else:
                configured_mime = _default_resource_mime_type_for_callable(fn)

            handler = get(
                path=path,
                **_build_standalone_route_kwargs(
                    route_kwargs,
                    fn=fn,
                    forced_opt=forced_opt,
                    default_opt={
                        opt_keys.resource_description: description or fn.__doc__ or "",
                        opt_keys.resource_mime_type: configured_mime,
                    },
                ),
            )(
                _wrap_standalone_response(
                    fn,
                    responder=lambda res: _to_resource_response(res, media_type=configured_mime),
                    path=path,
                    dependencies=route_kwargs.get("dependencies"),
                    allow_body=False,
                )
            )
            self.plugin.register_dynamic_handler(handler)
            return fn

        return decorator

    def prompt(
        self,
        name: "str | None" = None,
        *,
        after_request: "AfterRequestHookHandler | None" = None,
        after_response: "AfterResponseHookHandler | None" = None,
        background: "BackgroundTask | BackgroundTasks | None" = None,
        before_request: "BeforeRequestHookHandler | None" = None,
        cache: "bool | int | type[CACHE_FOREVER]" = False,
        cache_control: "CacheControlHeader | None" = None,
        cache_key_builder: "CacheKeyBuilder | None" = None,
        dependencies: "Dependencies | None" = None,
        dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        etag: "ETag | None" = None,
        exception_handlers: "ExceptionHandlersMap | None" = None,
        guards: "Sequence[Guard] | None" = None,
        media_type: "MediaType | str | None" = None,
        middleware: "Sequence[Middleware] | None" = None,
        route_name: "str | None" = None,
        opt: "Mapping[str, Any] | None" = None,
        request_class: "type[Request[Any, Any, Any]] | None" = None,
        response_class: "type[Response[Any]] | None" = None,
        response_cookies: "ResponseCookies | None" = None,
        response_headers: "ResponseHeaders | None" = None,
        return_dto: "type[AbstractDTO[Any]] | EmptyType | None" = Empty,
        signature_namespace: "Mapping[str, Any] | None" = None,
        status_code: "int | None" = None,
        sync_to_thread: "bool | None" = None,
        content_encoding: "str | None" = None,
        content_media_type: "str | None" = None,
        deprecated: "bool" = False,
        description: "str | None" = None,
        include_in_schema: "bool | EmptyType" = Empty,
        operation_class: "type[Operation]" = Operation,
        operation_id: "str | OperationIDCreator | None" = None,
        raises: "Sequence[type[HTTPException]] | None" = None,
        response_description: "str | None" = None,
        responses: "Mapping[int, ResponseSpec] | None" = None,
        security: "Sequence[SecurityRequirement] | None" = None,
        summary: "str | None" = None,
        tags: "Sequence[str] | None" = None,
        type_decoders: "TypeDecodersSequence | None" = None,
        type_encoders: "TypeEncodersMap | None" = None,
        handler_class: "Any" = Empty,
        plugin_configs: "Any" = Empty,
        upload_file_class: "Any" = Empty,
        title: "str | None" = None,
        arguments: "Sequence[dict[str, Any]] | None" = None,
        icons: "Sequence[dict[str, Any]] | None" = None,
        meta: "Mapping[str, Any] | None" = None,
        version: "str | None" = None,
        **kwargs: "Any",
    ) -> "Callable[[Callable[..., Any]], Callable[..., Any]]":
        """Decorator to register a function as an MCP prompt.

        This dynamically wraps the function inside a Litestar route handler
        and registers it to the plugin. Additional keyword arguments are
        passed through to Litestar's `get()` route decorator.
        """
        route_kwargs = _collect_route_handler_kwargs(locals())
        cleaned_title = clean_title(title)
        cleaned_arguments = (
            [copy.deepcopy(dict(item)) for item in arguments if isinstance(item, Mapping)]
            if arguments is not None
            else None
        )
        cleaned_icons = clean_icons(icons)
        cleaned_meta = clean_meta(meta)
        cleaned_version = _validate_version(version)

        def decorator(fn: "Callable[..., Any]") -> "Callable[..., Any]":
            prompt_name = name or fn.__name__
            path = (
                _standalone_internal_path(
                    self.config.base_path,
                    "prompts",
                    "v",
                    _version_path_slug(cleaned_version),
                    prompt_name,
                )
                if cleaned_version is not None
                else _standalone_internal_path(self.config.base_path, "prompts", prompt_name)
            )
            opt_keys = self.config.opt_keys
            forced_opt: dict[str, Any] = {opt_keys.prompt: prompt_name}
            if cleaned_arguments is not None:
                forced_opt[opt_keys.prompt_arguments] = copy.deepcopy(cleaned_arguments)
            if cleaned_version is not None:
                forced_opt[opt_keys.for_field("version", "prompt")] = cleaned_version
            _populate_forced_descriptors(
                forced_opt,
                title_key=opt_keys.prompt_title,
                icons_key=opt_keys.prompt_icons,
                meta_key=opt_keys.prompt_meta,
                title=cleaned_title,
                icons=cleaned_icons,
                meta=cleaned_meta,
            )
            fallback_encoders, handler_ref, _resolve_encoders = _make_type_encoders_resolver(
                self._kwargs.get("type_encoders"),
                route_kwargs.get("type_encoders"),
            )
            handler = get(
                path=path,
                **_build_standalone_route_kwargs(
                    route_kwargs,
                    fn=fn,
                    forced_opt=forced_opt,
                    default_opt={opt_keys.prompt_description: description or fn.__doc__ or ""},
                ),
            )(
                _wrap_standalone_response(
                    fn,
                    responder=lambda res: _to_json_response(
                        res, type_encoders=_resolve_encoders() or fallback_encoders
                    ),
                    path=path,
                    dependencies=route_kwargs.get("dependencies"),
                    allow_body=False,
                )
            )
            handler_ref.append(handler)
            self.plugin.register_dynamic_handler(handler)
            return fn

        return decorator

    def completion(
        self,
        handler: "Callable[..., Any] | None" = None,
        *,
        prompt: "str | None" = None,
        resource_template: "str | None" = None,
        argument: "str | None" = None,
        dependencies: "Mapping[str, Any] | None" = None,
    ) -> "Any":
        """Decorator to register an MCP completion callback on the underlying plugin.

        Supports both bare `@mcp.completion` and parameterized
        `@mcp.completion(prompt="...", argument="...")` forms.

        Args:
            handler: Completion callback when used as bare `@mcp.completion`.
            prompt: Optional prompt name targeted by this completion handler.
            resource_template: Optional resource template URI targeted by this completion handler.
            argument: Optional argument name scoped to `prompt` or `resource_template`.
            dependencies: Optional explicit Litestar dependency overrides for the completion handler.

        Returns:
            Either the registered handler or a decorator accepting the handler callable.
        """

        def _register(fn: "Callable[..., Any]") -> "Callable[..., Any]":
            raw_fn: object = fn
            if not callable(raw_fn):
                msg = f"@mcp.completion expected a callable, got {type(raw_fn).__name__}"
                raise TypeError(msg)
            self.plugin.register_completion(
                fn,
                prompt=prompt,
                resource_template=resource_template,
                argument=argument,
                dependencies=dependencies,
            )
            return fn

        if handler is not None:
            return _register(handler)
        return _register

    def add_provider(self, provider: "Provider") -> "None":
        """Register an additional MCP `Provider` on this server.

        Args:
            provider: Object satisfying the `Provider` protocol.
        """
        self.plugin.add_provider(provider)

    def add_transform(self, transform: "Transform") -> "None":
        """Register an additional reversible `Transform` on this server.

        Args:
            transform: Object satisfying the `Transform` protocol.
        """
        self.plugin.add_transform(transform)

    def mount(
        self,
        server: "MCP | LitestarMCP",
        *,
        namespace: "str | None" = None,
        transforms: "Sequence[Transform] | None" = None,
    ) -> "Provider":
        """Mount another `MCP` or `LitestarMCP` server onto this server in-process.

        Args:
            server: Child `MCP` or `LitestarMCP` server instance to compose.
            namespace: Optional namespace prefix applied as the outermost `Namespace` transform.
            transforms: Optional ordered transforms applied before any `namespace` prefix.

        Returns:
            The registered `MountedServerProvider` or `ScopedProvider`.

        Raises:
            ValueError: If `server` is this server or wraps its plugin, or if `namespace` is invalid.
            TypeError: If `server` is not an `MCP` or `LitestarMCP` instance, or if `transforms` is invalid.
        """
        if server is self:
            msg = "Cannot mount an MCP server onto itself"
            raise ValueError(msg)
        return self.plugin.mount(server, namespace=namespace, transforms=transforms)

    @classmethod
    def from_openapi(
        cls,
        spec: "Mapping[str, Any] | str | bytes | Path",
        *,
        name: "str | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        base_url: "str | None" = None,
        allowed_hosts: "Sequence[str] | None" = None,
        allow_insecure_http: "bool" = False,
        allow_private_networks: "bool" = False,
        headers: "Mapping[str, str] | None" = None,
        timeout: "float" = 30.0,
        include_operations: "Sequence[str] | None" = None,
        exclude_operations: "Sequence[str] | None" = None,
        include_tags: "Sequence[str] | None" = None,
        exclude_tags: "Sequence[str] | None" = None,
        config: "MCPConfig | None" = None,
        **kwargs: "Any",
    ) -> "MCP":
        """Create a standalone `MCP` server backed by an imported OpenAPI 3.x specification.

        Args:
            spec: OpenAPI 3.x mapping, raw JSON/YAML `str` or `bytes`, or local `Path`.
            name: Optional server and provider name overriding `spec['info']['title']`.
            client: Optional pre-configured `httpx2.AsyncClient` for outbound API calls.
            base_url: Explicit target API base URL overriding `spec['servers'][0]['url']`.
            allowed_hosts: Allowed outbound hostnames or `host:port` entries.
            allow_insecure_http: Opt-in to allow `http://` target URLs.
            allow_private_networks: Opt-in to allow loopback and private IP targets.
            headers: Static HTTP headers sent with outbound API requests.
            timeout: Positive finite request timeout in seconds.
            include_operations: Optional allowlist of OpenAPI operation names to expose.
            exclude_operations: Optional denylist of OpenAPI operation names to omit.
            include_tags: Optional allowlist of OpenAPI operation tags to expose.
            exclude_tags: Optional denylist of OpenAPI operation tags to omit.
            config: Optional `MCPConfig` passed to the constructed `MCP` server.
            **kwargs: Additional keyword arguments forwarded to `MCP.__init__`.

        Returns:
            A standalone `MCP` server exposing the imported OpenAPI provider.
        """
        from litestar_mcp.mcp.openapi_import import import_openapi

        provider = import_openapi(
            spec,
            name=name,
            client=client,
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
        server_name = name.strip() if isinstance(name, str) and name.strip() else provider.name
        server = cls(server_name, config=config, **kwargs)
        server.add_provider(provider)
        return server

    @classmethod
    def as_proxy(
        cls,
        target: "str | Any",
        *,
        name: "str | None" = None,
        namespace: "str | None" = None,
        allowed_hosts: "Sequence[str] | None" = None,
        allow_insecure_http: "bool" = False,
        allow_private_networks: "bool" = False,
        url_policy: "Any | None" = None,
        header_policy: "Any | None" = None,
        token_provider: "Any | None" = None,
        protocol_version: "str" = MCP_PROTOCOL_VERSION,
        timeout: "float" = 30.0,
        transport: "Any | None" = None,
        config: "MCPConfig | None" = None,
        **kwargs: "Any",
    ) -> "MCP":
        """Create a standalone `MCP` server proxying a remote MCP server URL or client.

        Args:
            target: Remote MCP Streamable HTTP endpoint URL or `RemoteMCPClient` instance.
            name: Optional server and provider name.
            namespace: Optional namespace prefix applied as the outermost `Namespace` transform.
            allowed_hosts: Allowed outbound hostnames or `host:port` entries when `url_policy` is `None`.
            allow_insecure_http: Opt-in to allow `http://` targets when `url_policy` is `None`.
            allow_private_networks: Opt-in to allow loopback and private IP targets when `url_policy` is `None`.
            url_policy: Optional explicit `OutboundURLPolicy` overriding shorthand allowlist flags.
            header_policy: Optional fail-closed `HeaderForwardingPolicy`.
            token_provider: Optional sync or async callable injecting upstream auth credentials.
            protocol_version: MCP protocol version used for upstream requests.
            timeout: Positive finite HTTP timeout in seconds.
            transport: Optional custom `httpx2.AsyncBaseTransport`.
            config: Optional `MCPConfig` passed to the constructed `MCP` server.
            **kwargs: Additional keyword arguments forwarded to `MCP.__init__`.

        Returns:
            A standalone `MCP` server exposing the configured remote proxy provider.
        """
        from litestar_mcp.mcp.proxy import create_proxy

        provider = create_proxy(
            target,
            name=name,
            namespace=namespace,
            allowed_hosts=allowed_hosts,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=allow_private_networks,
            url_policy=url_policy,
            header_policy=header_policy,
            token_provider=token_provider,
            protocol_version=protocol_version,
            timeout=timeout,
            transport=transport,
        )
        server_name = name.strip() if isinstance(name, str) and name.strip() else provider.name
        server = cls(server_name, config=config, **kwargs)
        server.add_provider(provider)
        return server

    def run(
        self,
        transport: "Literal['streamable-http', 'stdio']" = "streamable-http",
        **kwargs: "Any",
    ) -> "None":
        """Run the MCP server using the specified transport.

        Args:
            transport: The transport to use ("streamable-http" or "stdio").
            **kwargs: Arguments passed to the runner.
        """
        if transport == "streamable-http":
            self._run_streamable_http(**kwargs)
        elif transport == "stdio":
            self._run_stdio(**kwargs)
        else:
            msg = f"Unsupported transport: {transport}"  # type: ignore[unreachable]
            raise ValueError(msg)

    def _run_streamable_http(self, **kwargs: "Any") -> "None":
        """Run the Streamable HTTP server through Litestar's CLI."""
        args = ["run", *_convert_kwargs_to_flags(kwargs)]
        self._execute_cli(args)

    def _execute_cli(self, args: "list[str]") -> "None":
        """Execute the Litestar CLI programmatically."""
        from litestar_mcp._cli_compat import load_litestar_cli_primitives
        from litestar_mcp.core.exceptions import MissingDependencyError

        try:
            env_cls = load_litestar_cli_primitives().env
            from litestar.cli.main import litestar_group
        except (ImportError, MissingDependencyError) as exc:
            msg = (
                "Running streamable-http via MCP.run() requires Litestar's CLI and an ASGI server. "
                "Install 'litestar[uvicorn]' (or 'litestar[cli]' on Litestar 2) alongside 'litestar-mcp[cli]'."
            )
            raise ImportError(msg) from exc

        app_path = _resolve_litestar_app_env(self.app)
        if not app_path:
            msg = (
                "Could not resolve the Litestar application import path. "
                "Please expose the Litestar instance globally (e.g., 'app = mcp.app') "
                "or set the LITESTAR_APP environment variable."
            )
            raise RuntimeError(msg)

        os.environ["LITESTAR_APP"] = app_path

        env = env_cls.from_env(app_path)
        litestar_group.main(args=args, obj=env)

    def _run_stdio(
        self,
        *,
        stdio_context: "MCPStdioContext | None" = None,
        **kwargs: "Any",
    ) -> "None":
        """Run the server over stdio through the in-process transport.

        Keyword arguments are forwarded to `litestar_mcp.mcp.stdio.run_stdio`.
        """
        run_stdio(self.app, stdio_context=stdio_context or MCPStdioContext(), **kwargs)

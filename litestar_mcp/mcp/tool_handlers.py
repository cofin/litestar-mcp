"""Litestar route handler builders for MCP Tool instances."""

import copy
import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, get_type_hints

from litestar import Request
from litestar.di import NamedDependency
from litestar.exceptions import ImproperlyConfiguredException
from litestar.handlers import HTTPRouteHandler, post

from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.core.tools import Tool
from litestar_mcp.mcp.executor import require_internal_dispatch
from litestar_mcp.utils import set_mcp_metadata
from litestar_mcp.utils.handler_signature import advertise_parameter

if TYPE_CHECKING:
    from collections.abc import Sequence

    from litestar.di import Provide
    from litestar.types import Guard

    from litestar_mcp.utils.handler_signature import AdvertisedHandlerParameter

__all__ = (
    "build_controller_tool_handler",
    "build_tool_route_handler",
)


def _build_tool_endpoint_signature(
    tool: Tool,
    *,
    is_controller: bool,
) -> tuple[inspect.Signature, dict[str, Any], tuple["AdvertisedHandlerParameter", ...], dict[str, Any]]:
    """Build the native route signature and describe function inputs for the JSON body."""
    try:
        hints = get_type_hints(tool.fn, include_extras=True)
    except Exception as exc:
        msg = f"Cannot resolve type hints for tool {tool.name!r}: {exc}"
        raise ImproperlyConfiguredException(msg) from exc

    raw_sig = inspect.signature(tool.fn)
    params: list[inspect.Parameter] = []
    annotations: dict[str, Any] = {}
    tool_parameters: list[AdvertisedHandlerParameter] = []
    metadata_defaults: dict[str, Any] = {}
    wire_names: set[str] = set()
    di_params = tool.di_parameters
    stripped_parameters = tool.stripped_parameters
    raw_props = tool.parameters.get("properties")

    if is_controller:
        params.append(
            inspect.Parameter(
                name="self",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=Any,
            )
        )
        annotations["self"] = Any

    for pname, param in raw_sig.parameters.items():
        if pname == "self" or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        di_spec = di_params.get(pname)
        if di_spec is not None:
            if di_spec.source_kind == "litestar":
                litestar_ann = NamedDependency[Any]
                params.append(
                    inspect.Parameter(
                        name=pname,
                        kind=inspect.Parameter.KEYWORD_ONLY,
                        default=di_spec.default,
                        annotation=litestar_ann,
                    )
                )
                annotations[pname] = litestar_ann
            continue

        if tool.has_raw_schema or pname in stripped_parameters:
            continue

        ann = hints.get(pname, param.annotation)
        if ann is inspect.Parameter.empty:
            ann = Any

        prop_meta = raw_props.get(pname) if isinstance(raw_props, Mapping) else None
        raw_desc = prop_meta.get("description") if isinstance(prop_meta, Mapping) else None
        param_desc = raw_desc if isinstance(raw_desc, str) and raw_desc else None
        advertised = advertise_parameter(param.replace(annotation=ann), description=param_desc)
        if advertised.wire_name in wire_names:
            msg = f"Wire-name collision in tool {tool.name!r}: {advertised.wire_name!r}"
            raise ValueError(msg)
        wire_names.add(advertised.wire_name)
        tool_parameters.append(advertised)
        if param.default is inspect.Parameter.empty and not advertised.required:
            metadata_defaults[pname] = advertised.default

    params.append(
        inspect.Parameter(
            name="request",
            kind=inspect.Parameter.KEYWORD_ONLY,
            annotation=Request,
        )
    )
    annotations["request"] = Request

    ret_ann = hints.get("return", Any)
    annotations["return"] = ret_ann

    sig = inspect.Signature(parameters=params, return_annotation=ret_ann)
    return sig, annotations, tuple(tool_parameters), metadata_defaults


async def _merge_body_args(req: Any, kwargs: dict[str, Any], metadata_defaults: dict[str, Any]) -> dict[str, Any]:
    """Decode the synthesized endpoint's JSON body and merge endpoint kwargs."""
    merged = copy.deepcopy(metadata_defaults) if metadata_defaults else {}
    if req is not None:
        raw_body = await req.body()
        if raw_body:
            decoded = decode_json(raw_body)
            if isinstance(decoded, Mapping):
                merged.update(decoded)
    merged.update(kwargs)
    return merged


def _build_tool_metadata_and_opt(
    tool: Tool,
    tool_parameters: tuple["AdvertisedHandlerParameter", ...],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build `(metadata, route_opt)` dictionaries preserving explicit tool schemas and descriptors."""
    metadata: dict[str, Any] = {
        "type": "tool",
        "name": tool.name,
        "description": tool.description,
    }
    if tool.has_raw_schema:
        metadata["input_schema"] = copy.deepcopy(tool.parameters)
    if tool.annotations:
        metadata["annotations"] = copy.deepcopy(dict(tool.annotations))
    if tool.title:
        metadata["title"] = tool.title
    if tool.icons:
        metadata["icons"] = [copy.deepcopy(dict(item)) for item in tool.icons]
    if tool.meta:
        metadata["meta"] = copy.deepcopy(dict(tool.meta))
    output_policy = tool.output_schema_policy
    if output_policy is not None:
        metadata["output_schema"] = output_policy

    route_opt: dict[str, Any] = {
        "_mcp_synthesized_tool": True,
        "_mcp_tool_instance": tool,
    }
    if tool.has_raw_schema:
        route_opt["_mcp_raw_tool_args"] = True
    else:
        route_opt["_mcp_typed_tool_parameters"] = tool_parameters
    if tool.annotations:
        route_opt["mcp_annotations"] = copy.deepcopy(dict(tool.annotations))
    return metadata, route_opt


async def _invoke_tool_endpoint(
    tool: Tool,
    self_obj: Any,
    kwargs: dict[str, Any],
    *,
    litestar_di_names: frozenset[str],
    metadata_defaults: dict[str, Any],
) -> Any:
    """Separate Litestar-resolved dependencies from user arguments and execute `tool`."""
    req = kwargs.pop("request", None)
    resolved_deps = {pname: kwargs.pop(pname) for pname in litestar_di_names if pname in kwargs}
    call_args = await _merge_body_args(req, kwargs, metadata_defaults)
    ctx = ToolContext.from_connection(req) if req is not None else None
    target = tool.__get__(self_obj, type(self_obj)) if self_obj is not None else tool
    return await target.execute(call_args, context=ctx, resolved_dependencies=resolved_deps or None)


def _register_tool_endpoint(
    tool: Tool,
    *,
    path: str,
    is_controller: bool,
    guards: "Sequence[Guard]",
    dependencies: "dict[str, Any] | None",
) -> HTTPRouteHandler:
    """Build, annotate, attach metadata to, and register an internal POST tool handler."""
    sig, annotations, tool_parameters, metadata_defaults = _build_tool_endpoint_signature(
        tool, is_controller=is_controller
    )
    litestar_di_names = frozenset(pname for pname, spec in tool.di_parameters.items() if spec.source_kind == "litestar")

    if is_controller:

        async def _endpoint(self: Any, **kwargs: Any) -> Any:
            return await _invoke_tool_endpoint(
                tool,
                self,
                kwargs,
                litestar_di_names=litestar_di_names,
                metadata_defaults=metadata_defaults,
            )

        endpoint: Any = _endpoint
    else:

        async def _standalone_endpoint(**kwargs: Any) -> Any:
            return await _invoke_tool_endpoint(
                tool,
                None,
                kwargs,
                litestar_di_names=litestar_di_names,
                metadata_defaults=metadata_defaults,
            )

        endpoint = _standalone_endpoint

    endpoint.__name__ = f"_tool_endpoint_{tool.name}"
    endpoint.__qualname__ = f"_tool_endpoint_{tool.name}"
    endpoint.__doc__ = tool.description
    endpoint.__annotations__ = annotations
    setattr(endpoint, "__signature__", sig)

    metadata, route_opt = _build_tool_metadata_and_opt(tool, tool_parameters)
    set_mcp_metadata(endpoint, metadata)

    return post(
        path=path,
        guards=list(guards),
        dependencies=dependencies or None,
        include_in_schema=False,
        opt=route_opt,
    )(endpoint)


def build_controller_tool_handler(tool: Tool) -> HTTPRouteHandler:
    """Return a POST /tools/<name> handler that dispatches a bound controller tool."""
    handler_deps = {k: v for k, v in tool.dependencies.items() if k in tool.di_parameters}
    return _register_tool_endpoint(
        tool,
        path=f"/tools/{tool.name}",
        is_controller=True,
        guards=[require_internal_dispatch],
        dependencies=handler_deps or None,
    )


def build_tool_route_handler(
    tool: Tool,
    *,
    base_path: str,
    guards: "Sequence[Guard] | None" = None,
    dependencies: "dict[str, Provide] | None" = None,
) -> HTTPRouteHandler:
    """Return a standalone POST <base_path>/internal/tools/<name> handler for a tool."""
    if dependencies:
        tool = copy.copy(tool)
        tool.register_dependencies(dependencies)
    clean_base = base_path.rstrip("/")
    merged_deps: dict[str, Any] = dict(tool.dependencies)
    if dependencies:
        merged_deps.update(dependencies)
    return _register_tool_endpoint(
        tool,
        path=f"{clean_base}/internal/tools/{tool.name}",
        is_controller=False,
        guards=[require_internal_dispatch, *(guards or ())],
        dependencies=merged_deps or None,
    )

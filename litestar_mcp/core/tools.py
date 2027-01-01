"""Core tool abstraction with type-based context injection, universal DI, and msgspec argument validation."""

import copy
import functools
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from types import UnionType
from typing import Any, Union, cast, get_args, get_origin, get_type_hints

import anyio
import anyio.to_thread
import msgspec
from litestar import Request
from litestar.connection import ASGIConnection
from litestar.exceptions import ImproperlyConfiguredException
from litestar.serialization import get_serializer

from litestar_mcp._compat import (
    get_provider_sync_to_thread,
    is_provider,
    unwrap_provider_callable,
)
from litestar_mcp.core.context import MCP_REQUEST_CONTEXT_STATE_KEY, ToolContext
from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.schema_builder import (
    hoist_definitions,
    type_to_json_schema,
    type_to_output_schema,
    validate_output_schema_arg,
)
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.utils import strip_docstring_sections
from litestar_mcp.utils.handler_signature import (
    DIParameterSpec,
    _capture_class_dependencies,
    _parse_docstring_args,
    _read_raw_annotations,
    _unwrap_all_annotated_metadata,
    extract_di_parameter,
    has_dishka_parameters,
    has_elicitation_marker,
)

_logger = logging.getLogger(__name__)
_MAX_CONTAINER_DEPTH = 8

__all__ = (
    "DIParameterSpec",
    "Tool",
    "ToolArgumentError",
    "ToolCall",
    "ToolResult",
    "execute_tool_calls",
    "extract_di_parameter",
    "has_dishka_parameters",
    "tool",
)


class ToolCall(msgspec.Struct, kw_only=True):
    """A model-requested tool invocation."""

    name: "str"
    """Registered name of the tool to invoke."""
    call_id: "str"
    """Unique correlation identifier for this tool invocation."""
    arguments: "dict[str, Any]" = msgspec.field(default_factory=dict)
    """Model-supplied keyword arguments for the tool."""
    provider_metadata: "dict[str, dict[str, Any]]" = msgspec.field(default_factory=dict)
    """Provider-specific metadata attached to the tool call."""


class ToolResult(msgspec.Struct, kw_only=True):
    """The JSON-compatible outcome of one tool invocation."""

    call_id: "str"
    """Correlation identifier matching the originating `ToolCall.call_id`."""
    name: "str"
    """Name of the tool that produced this result."""
    content: "Any"
    """JSON-serializable return payload or error dict from the tool."""
    is_error: "bool" = False
    """Whether the tool invocation raised an error."""

    @property
    def result(self) -> "Any":
        """Alias for content."""
        return self.content

    @property
    def error(self) -> "str | None":
        """Error string if invocation failed, or None."""
        if not self.is_error:
            return None
        if isinstance(self.content, dict) and "error" in self.content:
            return str(self.content["error"])
        return str(self.content)


class ToolArgumentError(LitestarMCPError, ValueError):
    """Raised when model-supplied arguments fail validation against the tool's argument model."""


_MCP_CONTENT_RESULT_NAMES: "frozenset[str]" = frozenset(
    {
        "MCPBlobResource",
        "MCPInputRequiredResult",
        "MCPResourceLink",
        "MCPToolResult",
    }
)


class Tool:
    """Executable tool with a JSON Schema, msgspec argument model, and universal DI resolution."""

    __slots__ = (
        "_args_model",
        "_di_injected",
        "_injected",
        "_output_schema_policy",
        "_raw_schema",
        "_registered_dependencies",
        "annotations",
        "bound_instance",
        "dependencies",
        "description",
        "fn",
        "icons",
        "meta",
        "name",
        "output_schema",
        "parameters",
        "title",
    )

    name: str
    title: str | None
    description: str
    parameters: dict[str, Any]
    output_schema: dict[str, Any] | None
    annotations: dict[str, Any]
    icons: list[dict[str, Any]] | None
    meta: dict[str, Any] | None
    bound_instance: Any | None
    fn: Callable[..., Any]
    dependencies: dict[str, Any]
    _registered_dependencies: dict[str, Any]
    _di_injected: dict[str, DIParameterSpec]
    _output_schema_policy: dict[str, Any] | bool | None
    _raw_schema: bool

    def __init__(
        self,
        fn: "Callable[..., Any]",
        *,
        name: "str | None" = None,
        title: "str | None" = None,
        description: "str | None" = None,
        dependencies: "Mapping[str, Any] | None" = None,
        output_schema: "dict[str, Any] | bool | None" = None,
        annotations: "Mapping[str, Any] | None" = None,
        icons: "Sequence[dict[str, Any]] | None" = None,
        meta: "Mapping[str, Any] | None" = None,
        read_only: "bool | None" = None,
        bound_instance: "Any | None" = None,
        _args_model: "type[Any] | None" = None,
        _injected: "dict[str, Callable[[ToolContext], Any]] | None" = None,
        _di_injected: "dict[str, DIParameterSpec] | None" = None,
        parameters: "dict[str, Any] | None" = None,
        _enclosing_dependencies: "Mapping[str, Any] | None" = None,
        _raw_schema: "bool" = False,
    ) -> "None":
        self.fn = fn
        self.bound_instance = bound_instance
        self._registered_dependencies = dict(_enclosing_dependencies or {})
        self.name = str(name or getattr(fn, "__name__", "tool"))
        cleaned_title = title.strip() if isinstance(title, str) else None
        self.title = cleaned_title or None
        if description is not None:
            self.description = description.strip()
        else:
            raw_doc = inspect.getdoc(fn)
            self.description = strip_docstring_sections(raw_doc) if raw_doc else ""
        self.dependencies = dict(dependencies) if dependencies is not None else {}
        merged_annotations: dict[str, Any] = dict(annotations) if annotations is not None else {}
        if read_only is not None:
            merged_annotations["readOnlyHint"] = bool(read_only)
        self.annotations = merged_annotations
        self.icons = [copy.deepcopy(dict(item)) for item in icons] if icons else None
        self.meta = copy.deepcopy(dict(meta)) if meta else None
        resolved_output, resolved_policy = self._resolve_output_schema(fn, output_schema)
        self.output_schema = resolved_output
        self._output_schema_policy = resolved_policy
        self._raw_schema = bool(_raw_schema)

        if parameters is not None and _injected is not None:
            self._args_model = _args_model
            self._injected = _injected
            self._di_injected = dict(_di_injected or {})
            self.parameters = copy.deepcopy(dict(parameters))
            return

        effective_deps: dict[str, Any] = {}
        if _enclosing_dependencies:
            effective_deps.update(_enclosing_dependencies)
        effective_deps.update(self.dependencies)

        param_schema, args_model, injected, di_injected = self._build_tool_schema(
            self.name,
            fn,
            explicit_dependencies=effective_deps,
            defer_unknown_types="self" in inspect.signature(fn).parameters,
        )
        self.parameters = param_schema
        self._args_model = args_model
        self._injected = injected
        self._di_injected = di_injected

    def __get__(self, instance: "Any", owner: "type[Any] | None" = None) -> "Tool":
        """Support descriptor binding when a tool is accessed on a controller or class instance."""
        if instance is None:
            return self
        return Tool(
            self.fn,
            name=self.name,
            title=self.title,
            description=self.description,
            dependencies=self.dependencies,
            output_schema=self._output_schema_policy,
            annotations=self.annotations,
            icons=self.icons,
            meta=self.meta,
            bound_instance=instance,
            _args_model=self._args_model,
            _injected=self._injected,
            _di_injected=self._di_injected,
            parameters=self.parameters,
            _raw_schema=self._raw_schema,
        )

    def __call__(self, *args: "Any", **kwargs: "Any") -> "Any":
        """Invoke the underlying callable directly."""
        if self.bound_instance is not None:
            return self.fn(self.bound_instance, *args, **kwargs)
        return self.fn(*args, **kwargs)

    @property
    def stripped_parameters(self) -> "set[str]":
        """Names of parameters injected from context or DI rather than passed by the caller."""
        return set(self._injected.keys()) | set(self._di_injected.keys())

    @property
    def di_parameters(self) -> "dict[str, DIParameterSpec]":
        """Return mapping of DI-injected parameter names to their specifications."""
        return dict(self._di_injected)

    @property
    def input_schema(self) -> "dict[str, Any]":
        """JSON Schema representing tool inputs."""
        return self.parameters

    @property
    def has_raw_schema(self) -> "bool":
        """Return whether this tool was built from a raw JSON Schema (`Tool.from_schema`)."""
        return self._raw_schema

    @property
    def output_schema_policy(self) -> "dict[str, Any] | bool | None":
        """Return the configured output schema policy (`dict`, `True`, `False`, or `None`)."""
        if isinstance(self._output_schema_policy, dict):
            return copy.deepcopy(self._output_schema_policy)
        return self._output_schema_policy

    def register_dependencies(self, controller_dependencies: "Mapping[str, Any]") -> "None":
        """Merge controller-level dependencies and rebuild the tool schema."""
        self._registered_dependencies = {**self._registered_dependencies, **controller_dependencies}
        merged = {**self._registered_dependencies, **self.dependencies}
        if self._raw_schema:
            self.dependencies = merged
            return
        param_schema, args_model, injected, di_injected = self._build_tool_schema(
            self.name,
            self.fn,
            explicit_dependencies=merged,
            defer_unknown_types=False,
        )
        self.parameters = param_schema
        self._args_model = args_model
        self._injected = injected
        self._di_injected = di_injected

    @classmethod
    def from_schema(
        cls,
        name: "str",
        description: "str | None" = None,
        parameters: "dict[str, Any] | None" = None,
        call: "Callable[..., Any] | None" = None,
        *,
        title: "str | None" = None,
        output_schema: "dict[str, Any] | bool | None" = None,
        annotations: "Mapping[str, Any] | None" = None,
        icons: "Sequence[dict[str, Any]] | None" = None,
        meta: "Mapping[str, Any] | None" = None,
        read_only: "bool | None" = None,
    ) -> "Tool":
        """Construct a tool instance from an explicit JSON schema and callable."""
        param_schema = (
            copy.deepcopy(dict(parameters)) if parameters is not None else {"type": "object", "properties": {}}
        )
        if call is None:

            async def _noop(**_: Any) -> None:
                pass

            target_call = _noop
        else:
            target_call = call
        raw_props = param_schema.get("properties")
        schema_prop_names = set(raw_props.keys()) if isinstance(raw_props, Mapping) else set()
        injected: dict[str, Callable[[ToolContext], Any]] = {}
        try:
            call_sig = inspect.signature(target_call)
        except (TypeError, ValueError):
            call_sig = None
        if call_sig is not None:
            try:
                call_hints = get_type_hints(target_call, include_extras=True)
            except (NameError, TypeError, ValueError):
                call_hints = _read_raw_annotations(target_call)
            for pname, param in call_sig.parameters.items():
                if (
                    pname == "self"
                    or pname in schema_prop_names
                    or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
                ):
                    continue
                hint = call_hints.get(pname, param.annotation)
                if hint is not inspect.Parameter.empty and is_injected_parameter(hint):
                    injected[pname] = _resolve_injector(hint)
        return cls(
            target_call,
            name=name,
            title=title,
            description=description,
            output_schema=output_schema,
            annotations=annotations,
            icons=icons,
            meta=meta,
            read_only=read_only,
            parameters=param_schema,
            _args_model=None,
            _injected=injected,
            _di_injected={},
            _raw_schema=True,
        )

    def to_json_schema(self) -> "dict[str, Any]":
        """Return the JSON schema representation exposed to LLMs."""
        schema: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
        if self.output_schema is not None:
            schema["output_schema"] = copy.deepcopy(self.output_schema)
        return schema

    async def execute(
        self,
        arguments: "Mapping[str, Any] | None" = None,
        *,
        context: "ToolContext | None" = None,
        resolved_dependencies: "Mapping[str, Any] | None" = None,
    ) -> "Any":
        """Validate caller arguments, inject trusted context and DI parameters, and execute the tool."""
        raw_args = dict(arguments or {})
        forbidden = [name for name in raw_args if name in self._di_injected or name in self._injected]
        if forbidden:
            msg = f"Failed to validate arguments: unexpected injected parameter(s): {', '.join(sorted(forbidden))}"
            raise ToolArgumentError(msg)

        if self._args_model is not None:
            try:
                converted = msgspec.convert(raw_args, self._args_model, strict=False)
            except (msgspec.ValidationError, msgspec.DecodeError) as exc:
                msg = f"Failed to validate arguments: {exc}"
                raise ToolArgumentError(msg) from exc
            kwargs = dict(msgspec.structs.asdict(converted))
        else:
            kwargs = raw_args

        if resolved_dependencies:
            for di_name, di_val in resolved_dependencies.items():
                if di_name in self._di_injected:
                    kwargs[di_name] = di_val
        effective_ctx = context or ToolContext()
        for param_name, injector in self._injected.items():
            kwargs[param_name] = injector(effective_ctx)

        callable_fn = functools.partial(self.fn, self.bound_instance) if self.bound_instance is not None else self.fn

        async with AsyncExitStack() as exit_stack:
            unresolved_specs = [spec for name, spec in self._di_injected.items() if name not in kwargs]
            if unresolved_specs:
                resolved_di = await _resolve_di_parameters(
                    unresolved_specs,
                    effective_ctx,
                    exit_stack,
                    tool_name=self.name,
                )
                kwargs.update(resolved_di)

            if inspect.iscoroutinefunction(self.fn):
                result = await callable_fn(**kwargs)
            else:
                result = await anyio.to_thread.run_sync(functools.partial(callable_fn, **kwargs))
            if inspect.iscoroutine(result):
                result = await result

        result_cls = type(result)
        if any(
            getattr(base, "__module__", None) == "litestar_mcp.mcp.content"
            and getattr(base, "__name__", None) in _MCP_CONTENT_RESULT_NAMES
            for base in result_cls.__mro__
        ):
            return result
        if (
            isinstance(result, (list, tuple))
            and result
            and all(
                getattr(type(item), "__module__", None) == "litestar_mcp.mcp.content"
                and getattr(type(item), "__name__", None) in {"MCPBlobResource", "MCPResourceLink"}
                for item in result
            )
        ):
            return list(result)
        serializer = get_serializer(effective_ctx.type_encoders) if effective_ctx.type_encoders else None
        return decode_json(encode_json(result, serializer=serializer))

    @staticmethod
    def _resolve_output_schema(
        fn: "Callable[..., Any]",
        output_schema: "Any",
    ) -> "tuple[dict[str, Any] | None, dict[str, Any] | bool | None]":
        """Validate and resolve `output_schema` into `(resolved_schema, stored_policy)`."""
        if output_schema is None:
            return None, None
        if isinstance(output_schema, bool):
            if output_schema is False:
                return None, False
            try:
                hints = get_type_hints(fn, include_extras=True)
            except (NameError, TypeError, ValueError):
                hints = _read_raw_annotations(fn)
            ret_hint = hints.get("return", inspect.Signature.empty)
            return type_to_output_schema(ret_hint), True
        resolved = validate_output_schema_arg(output_schema)
        if isinstance(resolved, dict):
            return resolved, copy.deepcopy(resolved)
        return None, resolved

    @classmethod
    def _build_tool_schema(
        cls,
        name: str,
        fn: "Callable[..., Any]",
        *,
        explicit_dependencies: "Mapping[str, Any] | None" = None,
        defer_unknown_types: bool = False,
    ) -> "tuple[dict[str, Any], type[Any] | None, dict[str, Callable[[ToolContext], Any]], dict[str, DIParameterSpec]]":
        """Build JSON Schema, typed arguments model, and injected dependencies for a tool callable."""
        try:
            type_hints = get_type_hints(fn, include_extras=True)
        except NameError as exc:
            msg = f"Tool {getattr(fn, '__qualname__', name)!r} has unresolvable annotations: {exc}"
            raise ImproperlyConfiguredException(msg) from exc
        except (TypeError, ValueError):
            type_hints = _read_raw_annotations(fn)

        sig = inspect.signature(fn)
        doc_param_descriptions = _parse_docstring_args(inspect.getdoc(fn))
        injected: dict[str, Callable[[ToolContext], Any]] = {}
        di_injected: dict[str, DIParameterSpec] = {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        fields: list[tuple[str, Any] | tuple[str, Any, Any]] = []

        for param in sig.parameters.values():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if param.name == "self":
                continue

            hint = type_hints.get(param.name, param.annotation)
            if hint is inspect.Parameter.empty:
                hint = Any

            if is_injected_parameter(hint):
                injected[param.name] = _resolve_injector(hint)
                continue

            if has_elicitation_marker(hint):
                injected[param.name] = _make_elicitation_injector(param.name, param.default)
                continue

            di_spec = extract_di_parameter(
                param.name,
                hint,
                default=param.default,
                explicit_dependencies=explicit_dependencies,
            )
            if di_spec is not None:
                di_injected[param.name] = di_spec
                continue

            prop_schema = type_to_json_schema(hint)
            if "description" not in prop_schema and param.name in doc_param_descriptions:
                prop_schema["description"] = doc_param_descriptions[param.name]
            properties[param.name] = prop_schema
            if param.default is inspect.Parameter.empty:
                required.append(param.name)
                fields.append((param.name, hint))
            else:
                fields.append((param.name, hint, param.default))

        param_schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            param_schema["required"] = required

        defs: dict[str, Any] = {}
        hoist_definitions(properties, defs)
        if defs:
            param_schema["$defs"] = defs

        args_model = cls._build_args_model(name, fields, defer_unknown_types=defer_unknown_types)
        return param_schema, args_model, injected, di_injected

    @staticmethod
    def _build_args_model(
        name: str,
        fields: "list[tuple[str, Any] | tuple[str, Any, Any]]",
        *,
        defer_unknown_types: bool,
    ) -> "type[Any] | None":
        try:
            args_model = msgspec.defstruct(
                f"{name}_arguments",
                fields,
                kw_only=True,
                forbid_unknown_fields=True,
            )
            msgspec.inspect.type_info(args_model)
        except TypeError as exc:
            if defer_unknown_types:
                return None
            msg = f"Tool {name!r} has invalid parameter types: {exc}"
            raise ImproperlyConfiguredException(msg) from exc
        return args_model


def tool(
    name_or_fn: "Callable[..., Any] | str | None" = None,
    *,
    name: "str | None" = None,
    title: "str | None" = None,
    description: "str | None" = None,
    dependencies: "Mapping[str, Any] | None" = None,
    output_schema: "dict[str, Any] | bool | None" = None,
    annotations: "Mapping[str, Any] | None" = None,
    icons: "Sequence[dict[str, Any]] | None" = None,
    meta: "Mapping[str, Any] | None" = None,
    read_only: "bool | None" = None,
) -> "Any":
    """Decorate a callable as an executable tool."""
    enclosing_deps = _capture_class_dependencies()
    if callable(name_or_fn):
        return Tool(
            name_or_fn,
            name=name,
            title=title,
            description=description,
            dependencies=dependencies,
            output_schema=output_schema,
            annotations=annotations,
            icons=icons,
            meta=meta,
            read_only=read_only,
            _enclosing_dependencies=enclosing_deps,
        )

    validate_output_schema_arg(output_schema)

    resolved_name = name or (name_or_fn if isinstance(name_or_fn, str) else None)

    def decorator(fn: "Callable[..., Any]") -> "Tool":
        captured = enclosing_deps or _capture_class_dependencies()
        return Tool(
            fn,
            name=resolved_name,
            title=title,
            description=description,
            dependencies=dependencies,
            output_schema=output_schema,
            annotations=annotations,
            icons=icons,
            meta=meta,
            read_only=read_only,
            _enclosing_dependencies=captured,
        )

    return decorator


async def execute_tool_calls(
    calls: "Sequence[ToolCall]",
    tools: "Mapping[str, Tool]",
    *,
    context: "ToolContext | None" = None,
) -> "list[ToolResult]":
    """Execute a sequence of tool calls concurrently, returning results in call order."""
    results: list[ToolResult | None] = [None] * len(calls)

    async def _run_single(idx: int, call: ToolCall) -> None:
        tool_obj = tools.get(call.name)
        if tool_obj is None:
            results[idx] = ToolResult(
                call_id=call.call_id,
                name=call.name,
                content={"error": f"Unknown tool: {call.name}"},
                is_error=True,
            )
            return
        try:
            output = await tool_obj.execute(call.arguments, context=context)
            results[idx] = ToolResult(
                call_id=call.call_id,
                name=call.name,
                content=output,
                is_error=False,
            )
        except ToolArgumentError as exc:
            results[idx] = ToolResult(
                call_id=call.call_id,
                name=call.name,
                content={"error": f"{type(exc).__name__}: {exc}"},
                is_error=True,
            )
        except Exception as exc:
            _logger.exception("Tool %r execution failed", call.name)
            results[idx] = ToolResult(
                call_id=call.call_id,
                name=call.name,
                content={"error": f"{type(exc).__name__}: Tool execution failed"},
                is_error=True,
            )

    async with anyio.create_task_group() as group:
        for i, call in enumerate(calls):
            group.start_soon(_run_single, i, call)

    return [r for r in results if r is not None]


def _is_mcp_request_context_type(unwrapped: "Any") -> "bool":
    if isinstance(unwrapped, str):
        return unwrapped == "MCPRequestContext"
    return (
        isinstance(unwrapped, type)
        and unwrapped.__name__ == "MCPRequestContext"
        and unwrapped.__module__ == "litestar_mcp.mcp.service"
    )


def _extract_mcp_context(ctx: "ToolContext") -> "Any | None":
    if ctx.mcp_context is not None:
        return ctx.mcp_context
    req = ctx.request
    if req is not None:
        scope = getattr(req, "scope", None)
        if isinstance(scope, Mapping):
            scope_state = scope.get("state")
            if isinstance(scope_state, Mapping):
                return scope_state.get(MCP_REQUEST_CONTEXT_STATE_KEY)
    return None


def is_injected_parameter(annotation: "Any") -> "bool":
    """Return whether an annotation indicates an injected context parameter."""
    unwrapped = _unwrap_type(annotation)
    if unwrapped is ToolContext or _is_mcp_request_context_type(unwrapped):
        return True
    if isinstance(unwrapped, type):
        if issubclass(unwrapped, ToolContext):
            return True
        if issubclass(unwrapped, ASGIConnection):
            return True
    return False


def _unwrap_type(annotation: "Any") -> "Any":
    inner, _ = _unwrap_all_annotated_metadata(annotation)
    origin = get_origin(inner)
    if origin in (Union, UnionType):
        non_none = [arg for arg in get_args(inner) if arg is not type(None)]
        if len(non_none) == 1:
            return _unwrap_type(non_none[0])
    return inner


def _resolve_injector(hint: "Any") -> "Callable[[ToolContext], Any]":
    unwrapped = _unwrap_type(hint)
    if _is_mcp_request_context_type(unwrapped):
        return _extract_mcp_context
    if unwrapped is ToolContext or (isinstance(unwrapped, type) and issubclass(unwrapped, ToolContext)):
        return lambda ctx: ctx
    if isinstance(unwrapped, type) and issubclass(unwrapped, ASGIConnection):
        return lambda ctx: ctx.request
    return lambda ctx: ctx


def _make_elicitation_injector(
    param_name: "str",
    default: "Any" = inspect.Parameter.empty,
) -> "Callable[[ToolContext], Any]":
    """Build a tool-context injector reading resolved declarative elicitation values."""

    def _inject_elicitation(ctx: "ToolContext") -> "Any":
        mcp_ctx = _extract_mcp_context(ctx)
        if mcp_ctx is not None:
            values = getattr(mcp_ctx, "_elicitation_values", None)
            if isinstance(values, Mapping) and param_name in values:
                return values[param_name]
        if default is not inspect.Parameter.empty:
            return default
        msg = f"Elicited parameter {param_name!r} was not resolved before tool execution"
        raise RuntimeError(msg)

    return _inject_elicitation


async def _resolve_di_parameters(
    specs: "Sequence[DIParameterSpec]",
    ctx: "ToolContext",
    exit_stack: "AsyncExitStack",
    *,
    tool_name: "str",
) -> "dict[str, Any]":
    resolved: dict[str, Any] = {}
    dishka_req_container: Any | None = None

    for spec in specs:
        if ctx.dependency_resolver is not None:
            custom_val = ctx.dependency_resolver(spec.name, spec.type_hint, ctx)
            if inspect.isawaitable(custom_val):
                custom_val = await custom_val
            if custom_val is not inspect.Parameter.empty:
                resolved[spec.name] = custom_val
                continue

        if spec.provider is not None and (
            is_provider(spec.provider)
            or callable(getattr(spec.provider, "fn", None))
            or callable(getattr(spec.provider, "dependency", None))
        ):
            resolved[spec.name] = await _invoke_callable_provider(spec.provider, exit_stack)
            continue

        di_ctx = _find_litestar_di_context(ctx)
        if di_ctx is not None:
            found_di, di_val = await _resolve_from_di_context(di_ctx, spec)
            if found_di:
                resolved[spec.name] = di_val
                continue

        if spec.source_kind == "dishka" or (
            spec.source_kind in {"container", "litestar"} and _find_dishka_container(ctx) is not None
        ):
            if dishka_req_container is None:
                dishka_req_container = await _acquire_dishka_request_container(ctx, exit_stack)
            if dishka_req_container is not None:
                try:
                    resolved[spec.name] = await dishka_req_container.get(
                        spec.type_hint,
                        component=spec.component,
                    )
                    continue
                except Exception:
                    if spec.source_kind == "dishka" and spec.default is inspect.Parameter.empty:
                        raise

        generic_container = _find_generic_container(ctx)
        if generic_container is not None:
            found, val = await _resolve_from_generic_container(generic_container, spec.type_hint, exit_stack)
            if found:
                resolved[spec.name] = val
                continue

        if spec.default is not inspect.Parameter.empty:
            resolved[spec.name] = spec.default
            continue

        msg = f"Cannot resolve dependency parameter {spec.name!r} ({spec.type_hint!r}) for tool {tool_name!r}"
        raise ImproperlyConfiguredException(msg)

    return resolved


async def _invoke_callable_provider(
    provider: "Any",
    exit_stack: "AsyncExitStack",
) -> "Any":
    dep_fn = unwrap_provider_callable(provider)
    if dep_fn is None:
        msg = f"Dependency provider {provider!r} does not expose a callable factory"
        raise ImproperlyConfiguredException(msg)
    if inspect.isasyncgenfunction(dep_fn):
        cm = asynccontextmanager(dep_fn)()
        return await exit_stack.enter_async_context(cm)
    if inspect.isgeneratorfunction(dep_fn):
        sync_cm = contextmanager(dep_fn)()
        return exit_stack.enter_context(sync_cm)
    if inspect.iscoroutinefunction(dep_fn):
        return await dep_fn()
    if get_provider_sync_to_thread(provider) is True:
        return await anyio.to_thread.run_sync(dep_fn)
    res = dep_fn()
    if inspect.isawaitable(res):
        return await res
    return res


def _find_litestar_di_context(ctx: "ToolContext") -> "Any | None":
    for candidate in (ctx.container, getattr(getattr(ctx.request, "app", None), "dependency_context", None)):
        if candidate is not None and callable(getattr(candidate, "resolve", None)):
            return candidate
    return None


async def _resolve_from_di_context(di_context: "Any", spec: "DIParameterSpec") -> "tuple[bool, Any]":
    keys: list[Any] = [spec.name]
    if spec.type_hint is not Any and spec.type_hint is not inspect.Parameter.empty:
        keys.append(spec.type_hint)
    for key in keys:
        try:
            val = di_context.resolve(key)
            if inspect.isawaitable(val):
                val = await val
        except Exception:
            _logger.debug("Litestar DIContext resolution failed for key %r", key, exc_info=True)
            continue
        return True, val
    return False, None


def _is_dishka_container(container: "Any") -> "bool":
    if container is None:
        return False
    mod = getattr(type(container), "__module__", "")
    return mod.startswith("dishka") or hasattr(container, "registry")


def _find_dishka_container(ctx: "ToolContext") -> "Any | None":
    if _is_dishka_container(ctx.dishka_container):
        return ctx.dishka_container
    if _is_dishka_container(ctx.container):
        return ctx.container
    req = ctx.request
    if req is not None:
        req_state = getattr(req, "state", None)
        if req_state is not None:
            c = getattr(req_state, "dishka_container", None)
            if _is_dishka_container(c):
                return c
        app = getattr(req, "app", None)
        app_state = getattr(app, "state", None)
        if app_state is not None:
            c = getattr(app_state, "dishka_container", None)
            if _is_dishka_container(c):
                return c
    return None


async def _acquire_dishka_request_container(
    ctx: "ToolContext",
    exit_stack: "AsyncExitStack",
) -> "Any | None":
    req = ctx.request
    if req is not None:
        req_state = getattr(req, "state", None)
        req_container = getattr(req_state, "dishka_container", None) if req_state is not None else None
        if _is_dishka_container(req_container):
            scope_name = getattr(getattr(getattr(req_container, "registry", None), "scope", None), "name", "")
            if scope_name != "APP":
                return req_container

    container = _find_dishka_container(ctx)
    if container is None:
        return None

    registry = getattr(container, "registry", None)
    scope_name = getattr(getattr(registry, "scope", None), "name", "")
    if scope_name == "APP" and callable(container):
        dishka_ctx: dict[Any, Any] = {ASGIConnection: req, Request: req}
        return await exit_stack.enter_async_context(cast("Any", container(context=dishka_ctx)))
    return container


def _find_generic_container(ctx: "ToolContext") -> "Any | None":
    if ctx.container is not None and not _is_dishka_container(ctx.container):
        return ctx.container
    req = ctx.request
    if req is not None:
        for state_owner in (req, getattr(req, "app", None)):
            state = getattr(state_owner, "state", None)
            if state is None:
                continue
            for attr in ("wireup_container", "svcs_registry", "di_container", "container"):
                val = getattr(state, attr, None)
                if val is not None and not hasattr(val, "_mock_return_value"):
                    return val
    return None


async def _try_call_container_method(
    method: "Callable[..., Any]",
    type_hint: "Any",
) -> "tuple[bool, Any]":
    try:
        val = method(type_hint)
        if inspect.isawaitable(val):
            val = await val
    except Exception:
        _logger.debug("Container resolution method %r failed for %r", method, type_hint, exc_info=True)
        return False, None
    return True, val


async def _resolve_from_generic_container(
    container: "Any",
    type_hint: "Any",
    exit_stack: "AsyncExitStack",
    *,
    _seen: "set[int] | None" = None,
    _depth: "int" = 0,
) -> "tuple[bool, Any]":
    seen = _seen if _seen is not None else set()
    container_id = id(container)
    if _depth >= _MAX_CONTAINER_DEPTH or container_id in seen:
        return False, None
    seen.add(container_id)
    for method_name in ("aget", "get", "resolve"):
        method = getattr(container, method_name, None)
        if callable(method):
            found, val = await _try_call_container_method(method, type_hint)
            if found:
                return True, val

    if callable(container):
        try:
            scoped: Any = container()
            entered: Any = None
            has_context = False
            if hasattr(scoped, "__aenter__"):
                entered = await exit_stack.enter_async_context(scoped)
                has_context = True
            elif hasattr(scoped, "__enter__"):
                entered = exit_stack.enter_context(scoped)
                has_context = True
            if has_context:
                return await _resolve_from_generic_container(
                    entered,
                    type_hint,
                    exit_stack,
                    _seen=seen,
                    _depth=_depth + 1,
                )
        except Exception:
            _logger.debug("Scoped container resolution failed for %r", type_hint, exc_info=True)
            return False, None

    return False, None

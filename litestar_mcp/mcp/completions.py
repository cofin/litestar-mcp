"""Pluggable MCP `completion/complete` registry, models, and decorator."""

import functools
import inspect
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from types import UnionType
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin, get_type_hints

import anyio.to_thread
import msgspec

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = (
    "MAX_COMPLETION_VALUES",
    "CompletionArgument",
    "CompletionContext",
    "CompletionRef",
    "CompletionRegistration",
    "CompletionRegistry",
    "CompletionResult",
    "mcp_completion",
    "normalize_completion_result",
)

MAX_COMPLETION_VALUES: int = 100
"""Maximum number of completion suggestions returned per MCP `completion/complete` response."""


def _validate_non_empty_string(value: "str", field_name: "str") -> "str":
    """Validate that a target or argument identifier is a non-empty string."""
    raw: object = value
    if not isinstance(raw, str):
        msg = f"{field_name} must be a non-empty string, got {type(raw).__name__}"
        raise TypeError(msg)
    stripped = raw.strip()
    if not stripped:
        msg = f"{field_name} must be a non-empty string"
        raise ValueError(msg)
    return stripped


def _validate_optional_total(total: "Any") -> "int | None":
    """Validate optional completion total as a non-negative integer excluding booleans."""
    if total is None:
        return None
    if not isinstance(total, int):
        msg = f"Completion total must be a non-negative int, got {type(total).__name__}"
        raise TypeError(msg)
    if total is True or total is False or total < 0:
        msg = f"Completion total must be a non-negative integer, got {total!r}"
        raise ValueError(msg)
    return total


def _validate_string_sequence(raw_values: "Any") -> "tuple[str, ...]":
    """Validate that a sequence of completion values contains only strings."""
    if isinstance(raw_values, (str, bytes, bytearray)) or not isinstance(raw_values, Sequence):
        msg = f"Completion values must be a sequence of strings, got {type(raw_values).__name__}"
        raise TypeError(msg)
    items: list[str] = []
    for item in raw_values:
        if not isinstance(item, str):
            msg = f"Completion values must contain only strings, got {type(item).__name__}"
            raise TypeError(msg)
        items.append(item)
    return tuple(items)


def _normalize_target_spec(
    *,
    prompt: "str | None",
    resource_template: "str | None",
    argument: "str | None",
) -> "tuple[Literal['ref/prompt', 'ref/resource'] | None, str | None, str | None]":
    """Validate mutually exclusive prompt/resource_template targets and optional argument scope."""
    if prompt is not None and resource_template is not None:
        msg = "Specify either 'prompt' or 'resource_template', not both"
        raise ValueError(msg)

    ref_type: Literal["ref/prompt", "ref/resource"] | None = None
    target: str | None = None
    if prompt is not None:
        ref_type = "ref/prompt"
        target = _validate_non_empty_string(prompt, "prompt")
    elif resource_template is not None:
        ref_type = "ref/resource"
        target = _validate_non_empty_string(resource_template, "resource_template")

    argument_name: str | None = None
    if argument is not None:
        argument_name = _validate_non_empty_string(argument, "argument")
        if ref_type is None or target is None:
            msg = "Passing 'argument' requires 'prompt' or 'resource_template'"
            raise ValueError(msg)

    return ref_type, target, argument_name


def _is_annotation_named(annotation: "Any", expected_names: "set[str]", module_prefix: "str") -> "bool":
    """Check whether an annotation or forward-reference string matches a target class name."""
    if annotation is None or annotation is inspect.Parameter.empty:
        return False
    if isinstance(annotation, str):
        for raw_part in annotation.split("|"):
            part = raw_part.strip().strip("\"'")
            if "[" in part:
                part = part.split("[", 1)[0].strip()
            if not part or part == "None":
                continue
            if part in expected_names or part.rsplit(".", 1)[-1] in expected_names:
                return True
        return False
    target = get_origin(annotation) or annotation
    if target in (Union, UnionType):
        return any(
            _is_annotation_named(arg, expected_names, module_prefix)
            for arg in get_args(annotation)
            if arg is not type(None)
        )
    if isinstance(target, type):
        return target.__name__ in expected_names and target.__module__.startswith(module_prefix)
    return False


class CompletionRef(msgspec.Struct, frozen=True, kw_only=True):
    """MCP completion reference targeting a prompt or resource template."""

    type: Literal["ref/prompt", "ref/resource"]
    """Completion target reference kind (`"ref/prompt"` or `"ref/resource"`)."""
    name: str | None = None
    """Prompt name when `type` is `"ref/prompt"`."""
    uri: str | None = None
    """Resource template URI when `type` is `"ref/resource"`."""

    def __post_init__(self) -> "None":
        raw_type: object = self.type
        if raw_type == "ref/prompt":
            if not isinstance(self.name, str) or not self.name.strip():
                msg = "CompletionRef with type 'ref/prompt' requires a non-empty 'name'"
                raise ValueError(msg)
            if self.uri is not None:
                msg = "CompletionRef with type 'ref/prompt' must not specify 'uri'"
                raise ValueError(msg)
        elif raw_type == "ref/resource":
            if not isinstance(self.uri, str) or not self.uri.strip():
                msg = "CompletionRef with type 'ref/resource' requires a non-empty 'uri'"
                raise ValueError(msg)
            if self.name is not None:
                msg = "CompletionRef with type 'ref/resource' must not specify 'name'"
                raise ValueError(msg)
        else:
            msg = f"Unsupported completion reference type: {raw_type!r}"
            raise ValueError(msg)

    @property
    def target(self) -> "str":
        """Return the prompt name or resource template URI for this reference."""
        if self.type == "ref/prompt":
            if self.name is None:
                msg = "CompletionRef with type 'ref/prompt' is missing 'name'"
                raise ValueError(msg)
            return self.name
        if self.uri is None:
            msg = "CompletionRef with type 'ref/resource' is missing 'uri'"
            raise ValueError(msg)
        return self.uri


class CompletionArgument(msgspec.Struct, frozen=True, kw_only=True):
    """Argument name and partial string value supplied to `completion/complete`."""

    name: str
    """Name of the prompt or resource template argument being completed."""
    value: str
    """Current partial string value entered for the argument."""


class CompletionContext(msgspec.Struct, frozen=True, kw_only=True):
    """Previously resolved argument values forwarded in `completion/complete`."""

    arguments: dict[str, str] = msgspec.field(default_factory=dict)
    """Mapping of previously resolved argument names to their values."""


class CompletionResult(msgspec.Struct, frozen=True, kw_only=True):
    """Normalized MCP completion response enforcing the 100-item protocol cap."""

    values: tuple[str, ...] = ()
    """Ordered tuple of completion suggestion strings."""
    total: int | None = None
    """Optional total number of matches available before capping."""
    has_more: bool | None = None
    """Optional flag indicating whether additional matches exist beyond `values`."""

    def __post_init__(self) -> "None":
        _validate_optional_total(self.total)

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Serialize this completion result into the MCP `completion` payload shape."""
        capped = self.values[:MAX_COMPLETION_VALUES]
        truncated = len(self.values) > MAX_COMPLETION_VALUES
        has_more = bool(truncated or self.has_more is True)
        total = self.total
        if truncated:
            total = len(self.values) if total is None else max(total, len(self.values))
        payload: dict[str, Any] = {
            "values": list(capped),
            "hasMore": has_more,
        }
        if total is not None:
            payload["total"] = total
        return payload


class CompletionRegistration(msgspec.Struct, frozen=True, kw_only=True):
    """Registered completion callback paired with optional target scoping and DI overrides."""

    handler: Any
    """Callable producing completion suggestions for the matching target."""
    ref_type: Literal["ref/prompt", "ref/resource"] | None = None
    """Optional reference type filter (`"ref/prompt"` or `"ref/resource"`)."""
    target: str | None = None
    """Optional prompt name or resource template URI."""
    argument_name: str | None = None
    """Optional argument name scoped to `target`."""
    dependencies: dict[str, Any] = msgspec.field(default_factory=dict)
    """Explicit dependency overrides bound to this completion registration."""

    def __post_init__(self) -> "None":
        if not callable(self.handler):
            msg = f"Completion handler must be callable, got {type(self.handler).__name__}"
            raise TypeError(msg)
        if self.ref_type is not None and self.ref_type not in ("ref/prompt", "ref/resource"):
            msg = f"Unsupported completion ref_type: {self.ref_type!r}"  # type: ignore[unreachable]
            raise ValueError(msg)
        if self.target is not None:
            _validate_non_empty_string(self.target, "target")
            if self.ref_type is None:
                msg = "CompletionRegistration 'target' requires 'ref_type'"
                raise ValueError(msg)
        if self.argument_name is not None:
            _validate_non_empty_string(self.argument_name, "argument")
            if self.ref_type is None or self.target is None:
                msg = "CompletionRegistration 'argument_name' requires both 'ref_type' and 'target'"
                raise ValueError(msg)


def _attach_registration(
    fn: "Callable[..., Any]",
    *,
    ref_type: "Literal['ref/prompt', 'ref/resource'] | None",
    target: "str | None",
    argument_name: "str | None",
    dependencies: "Mapping[str, Any] | None",
) -> "Callable[..., Any]":
    """Attach a `CompletionRegistration` to `fn._mcp_completions` preserving stacked decorators."""
    registration = CompletionRegistration(
        handler=fn,
        ref_type=ref_type,
        target=target,
        argument_name=argument_name,
        dependencies=dict(dependencies) if dependencies is not None else {},
    )
    existing = getattr(fn, "_mcp_completions", None)
    if isinstance(existing, list):
        existing.append(registration)
    else:
        setattr(fn, "_mcp_completions", [registration])
    return fn


def mcp_completion(
    handler: "Callable[..., Any] | None" = None,
    *,
    prompt: "str | None" = None,
    resource_template: "str | None" = None,
    argument: "str | None" = None,
    dependencies: "Mapping[str, Any] | None" = None,
) -> "Any":
    """Mark a callable as an MCP argument completion handler.

    Supports both bare `@mcp_completion` and parameterized
    `@mcp_completion(prompt="...", argument="...")` usage, including stacked
    decorators targeting multiple prompts or resource templates.
    """
    ref_type, target, argument_name = _normalize_target_spec(
        prompt=prompt,
        resource_template=resource_template,
        argument=argument,
    )

    if handler is not None:
        raw_handler: object = handler
        if not callable(raw_handler):
            msg = f"@mcp_completion expected a callable, got {type(raw_handler).__name__}"
            raise TypeError(msg)
        return _attach_registration(
            handler,
            ref_type=ref_type,
            target=target,
            argument_name=argument_name,
            dependencies=dependencies,
        )

    def decorator(fn: "Callable[..., Any]") -> "Callable[..., Any]":
        raw_fn: object = fn
        if not callable(raw_fn):
            msg = f"@mcp_completion expected a callable, got {type(raw_fn).__name__}"
            raise TypeError(msg)
        return _attach_registration(
            fn,
            ref_type=ref_type,
            target=target,
            argument_name=argument_name,
            dependencies=dependencies,
        )

    return decorator


def normalize_completion_result(
    raw: "CompletionResult | Sequence[str] | Mapping[str, Any] | None",
) -> "CompletionResult":
    """Validate and normalize a completion handler return value into a capped `CompletionResult`."""
    raw_value: object = raw
    if raw_value is None:
        return CompletionResult(values=(), total=0, has_more=False)

    if isinstance(raw_value, CompletionResult):
        items = _validate_string_sequence(raw_value.values)
        total = _validate_optional_total(raw_value.total)
        truncated = len(items) > MAX_COMPLETION_VALUES
        capped = items[:MAX_COMPLETION_VALUES]
        if truncated:
            total = len(items) if total is None else max(total, len(items))
        has_more = True if truncated else raw_value.has_more
        return CompletionResult(values=capped, total=total, has_more=has_more)

    if isinstance(raw_value, Mapping):
        if "values" not in raw_value:
            msg = "Completion mapping result must contain a 'values' key"
            raise ValueError(msg)
        raw_items = raw_value["values"]
        items = () if raw_items is None else _validate_string_sequence(raw_items)
        total = _validate_optional_total(raw_value.get("total"))
        raw_has_more = raw_value["hasMore"] if "hasMore" in raw_value else raw_value.get("has_more")
        if raw_has_more is not None and not isinstance(raw_has_more, bool):
            msg = f"Completion 'hasMore' must be a bool, got {type(raw_has_more).__name__}"
            raise ValueError(msg)
        truncated = len(items) > MAX_COMPLETION_VALUES
        capped = items[:MAX_COMPLETION_VALUES]
        if truncated:
            total = len(items) if total is None else max(total, len(items))
        has_more = True if truncated else raw_has_more
        return CompletionResult(values=capped, total=total, has_more=has_more)

    if isinstance(raw_value, (str, bytes, bytearray)):
        msg = f"Completion handler cannot return bare {type(raw_value).__name__}; return a sequence of strings"
        raise TypeError(msg)

    if isinstance(raw_value, Sequence):
        items = _validate_string_sequence(raw_value)
        capped = items[:MAX_COMPLETION_VALUES]
        has_more = len(items) > MAX_COMPLETION_VALUES
        return CompletionResult(values=capped, total=len(items), has_more=has_more)

    msg = f"Unsupported completion result type: {type(raw_value).__name__}"
    raise TypeError(msg)


def _is_async_callable(fn: "Callable[..., Any]") -> "bool":
    """Return True if `fn` or its `__call__` method is an async coroutine function."""
    if inspect.iscoroutinefunction(fn):
        return True
    if not inspect.isfunction(fn) and not inspect.ismethod(fn):
        callable_type: type[Any] = type(fn)
        return any(inspect.iscoroutinefunction(vars(cls).get("__call__")) for cls in callable_type.__mro__)
    return False


def _build_completion_tool_context(request: "Any", effective_app: "Any") -> "Any":
    """Construct a `ToolContext` from an inbound request or fallback app state."""
    from litestar_mcp.core.context import ToolContext

    if request is not None:
        return ToolContext.from_connection(request)
    app_state = getattr(effective_app, "state", None) if effective_app is not None else None
    dishka_container = getattr(app_state, "dishka_container", None) if app_state is not None else None
    generic_container = None
    if app_state is not None:
        for attr in ("dishka_container", "wireup_container", "svcs_registry", "di_container", "container"):
            val = getattr(app_state, attr, None)
            if val is not None:
                generic_container = val
                break
    return ToolContext(
        request=None,
        container=generic_container,
        dishka_container=dishka_container,
    )


def _bind_completion_arguments(
    handler: "Callable[..., Any]",
    *,
    ref: "CompletionRef",
    argument: "CompletionArgument",
    context: "CompletionContext",
    mcp_context: "Any",
    request: "Any",
    explicit_dependencies: "Mapping[str, Any]",
) -> "tuple[dict[str, Any], list[Any]]":
    """Bind built-in completion kwargs and collect DI parameter specifications."""
    from litestar_mcp.utils.handler_signature import (
        DIParameterSpec,
        _read_raw_annotations,
        _unwrap_all_annotated_metadata,
        extract_di_parameter,
    )

    try:
        type_hints = get_type_hints(handler, include_extras=True)
    except (NameError, TypeError, ValueError):
        type_hints = _read_raw_annotations(handler)

    sig = inspect.signature(handler)
    kwargs: dict[str, Any] = {}
    di_specs: list[DIParameterSpec] = []
    builtin_values: dict[str, Any] = {
        "ref": ref,
        "argument": argument,
        "context": context,
        "name": argument.name,
        "value": argument.value,
        "context_arguments": context.arguments,
        "request": request,
    }

    for param in sig.parameters.values():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        ann = type_hints.get(param.name, param.annotation)
        inner_type, _ = _unwrap_all_annotated_metadata(ann)

        if param.name == "mcp_context" or _is_annotation_named(
            inner_type, {"MCPRequestContext"}, "litestar_mcp.mcp.service"
        ):
            kwargs[param.name] = mcp_context
        elif inner_type is CompletionRef:
            kwargs[param.name] = ref
        elif inner_type is CompletionArgument:
            kwargs[param.name] = argument
        elif inner_type is CompletionContext:
            kwargs[param.name] = context
        elif _is_annotation_named(inner_type, {"Request", "ASGIConnection"}, "litestar"):
            kwargs[param.name] = request
        elif param.name in builtin_values:
            kwargs[param.name] = builtin_values[param.name]
        else:
            di_spec = extract_di_parameter(
                param.name,
                ann,
                default=param.default,
                explicit_dependencies=explicit_dependencies or None,
            )
            if di_spec is not None:
                di_specs.append(di_spec)

    return kwargs, di_specs


class CompletionRegistry:
    """Specificity-ordered registry and dependency-injected executor for `completion/complete`."""

    def __init__(self) -> "None":
        self._registrations: dict[
            tuple[Literal["ref/prompt", "ref/resource"] | None, str | None, str | None],
            CompletionRegistration,
        ] = {}

    @property
    def has_handlers(self) -> "bool":
        """Return whether at least one completion handler is registered."""
        return bool(self._registrations)

    @property
    def entries(self) -> "tuple[CompletionRegistration, ...]":
        """Return all registered `CompletionRegistration` entries in insertion order."""
        return tuple(self._registrations.values())

    def register(
        self,
        target_handler: "CompletionRegistration | Callable[..., Any]",
        *,
        prompt: "str | None" = None,
        resource_template: "str | None" = None,
        argument: "str | None" = None,
        dependencies: "Mapping[str, Any] | None" = None,
    ) -> "tuple[CompletionRegistration, ...]":
        """Register a completion handler or decorated callable, replacing exact key collisions."""
        if isinstance(target_handler, CompletionRegistration):
            if any(val is not None for val in (prompt, resource_template, argument, dependencies)):
                msg = (
                    "Cannot pass 'prompt', 'resource_template', 'argument', or 'dependencies' "
                    "when registering a CompletionRegistration instance"
                )
                raise ValueError(msg)
            key = (target_handler.ref_type, target_handler.target, target_handler.argument_name)
            self._registrations[key] = target_handler
            return (target_handler,)

        raw_target: object = target_handler
        if not callable(raw_target):
            msg = (
                f"Completion target_handler must be callable or CompletionRegistration, got {type(raw_target).__name__}"
            )
            raise TypeError(msg)

        decorated = getattr(target_handler, "_mcp_completions", None)
        has_explicit_scope = any(val is not None for val in (prompt, resource_template, argument, dependencies))
        if isinstance(decorated, list) and decorated and not has_explicit_scope:
            registered: list[CompletionRegistration] = []
            for entry in decorated:
                if not isinstance(entry, CompletionRegistration):
                    msg = f"Invalid _mcp_completions entry on {target_handler!r}"
                    raise TypeError(msg)
                key = (entry.ref_type, entry.target, entry.argument_name)
                self._registrations[key] = entry
                registered.append(entry)
            return tuple(registered)

        ref_type, target, argument_name = _normalize_target_spec(
            prompt=prompt,
            resource_template=resource_template,
            argument=argument,
        )
        registration = CompletionRegistration(
            handler=target_handler,
            ref_type=ref_type,
            target=target,
            argument_name=argument_name,
            dependencies=dict(dependencies) if dependencies is not None else {},
        )
        key = (registration.ref_type, registration.target, registration.argument_name)
        self._registrations[key] = registration
        return (registration,)

    def resolve(self, ref: "CompletionRef", argument_name: "str") -> "CompletionRegistration | None":
        """Resolve the most specific completion registration matching `(ref, argument_name)`."""
        candidates: tuple[tuple[Literal["ref/prompt", "ref/resource"] | None, str | None, str | None], ...] = (
            (ref.type, ref.target, argument_name),
            (ref.type, ref.target, None),
            (ref.type, None, None),
            (None, None, None),
        )
        for key in candidates:
            registration = self._registrations.get(key)
            if registration is not None:
                return registration
        return None

    async def invoke(
        self,
        registration: "CompletionRegistration",
        *,
        ref: "CompletionRef",
        argument: "CompletionArgument",
        context: "CompletionContext | None" = None,
        mcp_context: "Any" = None,
        app: "Any" = None,
    ) -> "CompletionResult":
        """Invoke a registered completion handler with injected completion values and DI dependencies."""
        from litestar_mcp.core.tools import _resolve_di_parameters

        effective_context = context if context is not None else CompletionContext()
        request = getattr(mcp_context, "request", None) if mcp_context is not None else None
        effective_app = app if app is not None else (getattr(request, "app", None) if request is not None else None)

        explicit_dependencies: dict[str, Any] = {}
        app_dependencies = getattr(effective_app, "dependencies", None) if effective_app is not None else None
        if isinstance(app_dependencies, Mapping):
            explicit_dependencies.update(app_dependencies)
        if registration.dependencies:
            explicit_dependencies.update(registration.dependencies)

        tool_ctx = _build_completion_tool_context(request, effective_app)
        handler = registration.handler
        kwargs, di_specs = _bind_completion_arguments(
            handler,
            ref=ref,
            argument=argument,
            context=effective_context,
            mcp_context=mcp_context,
            request=request,
            explicit_dependencies=explicit_dependencies,
        )

        async with AsyncExitStack() as exit_stack:
            if di_specs:
                resolved_di = await _resolve_di_parameters(
                    di_specs,
                    tool_ctx,
                    exit_stack,
                    tool_name=f"completion:{registration.target or '*'}",
                )
                kwargs.update(resolved_di)

            if _is_async_callable(handler):
                raw_result = await handler(**kwargs)
            else:
                raw_result = await anyio.to_thread.run_sync(functools.partial(handler, **kwargs))
            if inspect.isawaitable(raw_result):
                raw_result = await raw_result

        return normalize_completion_result(raw_result)

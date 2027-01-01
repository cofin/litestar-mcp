"""Feature-detected compatibility helpers for Litestar 2.25+ and Litestar 3.0."""

import importlib
import inspect
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, cast

from litestar import Controller, Litestar, Request, Router
from litestar import constants as litestar_constants
from litestar import di as litestar_di
from litestar import params as litestar_params
from litestar.handlers import HTTPRouteHandler
from litestar.handlers.base import BaseRouteHandler
from litestar.response import Response
from litestar.response.base import ASGIResponse
from litestar.routes import HTTPRoute
from litestar.stores.memory import MemoryStore
from litestar.types import Empty

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from litestar.config.app import AppConfig
    from litestar.dto import AbstractDTO
    from litestar.types import ExceptionHandlersMap, Guard, TypeEncodersMap

__all__ = (
    "DEFAULT_MEMORY_STORE_MAX_ENTRIES",
    "DEFAULT_MEMORY_STORE_MAX_SIZE",
    "DEPENDENCY_KWARG_TYPES",
    "DI_DEPENDENCY_BASE",
    "HAS_BOUNDED_MEMORY_STORE",
    "HAS_LOGGING_CONFIG",
    "HAS_OWNERSHIP_LAYERS",
    "HAS_PROVIDER",
    "HAS_V3_RESPONSE",
    "HAS_V3_TO_RESPONSE",
    "PROVIDER_CLASSES",
    "RESERVED_KWARGS",
    "TYPE_DEPENDENCY_CLASS",
    "V3_HANDLER_DISPATCH_ATTRS",
    "bind_owning_app",
    "channels_plugin_supports_channel",
    "create_default_memory_store",
    "find_owning_app",
    "get_app_dependency_scope",
    "get_handler_body_field",
    "get_provider_sync_to_thread",
    "handler_to_response",
    "has_single_plugin",
    "import_v2_module",
    "invoke_route_handler",
    "is_di_shutdown_error",
    "is_provider",
    "iter_child_handlers",
    "iter_route_paths",
    "make_provider",
    "prepare_dynamic_handlers",
    "register_provider",
    "register_typed_provider",
    "resolve_handler_after_request",
    "resolve_handler_after_response",
    "resolve_handler_attr",
    "resolve_handler_before_request",
    "resolve_handler_data_dto",
    "resolve_handler_dependencies",
    "resolve_handler_exception_handlers",
    "resolve_handler_guards",
    "resolve_handler_layered_parameters",
    "resolve_handler_request_class",
    "resolve_handler_return_dto",
    "resolve_handler_signature_namespace",
    "resolve_handler_tags",
    "resolve_handler_type_encoders",
    "response_to_asgi_response",
    "unwrap_provider_callable",
)

_FALLBACK_RESERVED_KWARGS: frozenset[str] = frozenset({
    "state",
    "headers",
    "cookies",
    "body",
    "data",
    "query",
    "request",
    "socket",
    "scope",
})


class _SlottedDependencyBase:
    """Fallback slotted base class when Litestar 3 ``Dependency`` is absent."""

    __slots__ = ()


DEFAULT_MEMORY_STORE_MAX_SIZE: int = 100 * 1024 * 1024
DEFAULT_MEMORY_STORE_MAX_ENTRIES: int = 100_000
HAS_BOUNDED_MEMORY_STORE: bool = "max_size" in inspect.signature(MemoryStore.__init__).parameters
HAS_LOGGING_CONFIG: bool = "logging_config" in inspect.signature(Litestar.__init__).parameters
HAS_PROVIDER: bool = hasattr(litestar_di, "Provider")
HAS_OWNERSHIP_LAYERS: bool = hasattr(BaseRouteHandler, "ownership_layers")
HAS_V3_RESPONSE: bool = (
    "app" not in inspect.signature(cast("Callable[..., Any]", cast("Any", Response).to_asgi_response)).parameters
)
HAS_V3_TO_RESPONSE: bool = (
    "app" not in inspect.signature(cast("Callable[..., Any]", cast("Any", HTTPRouteHandler).to_response)).parameters
)

_RAW_RESERVED_KWARGS = getattr(litestar_constants, "RESERVED_KWARGS", None)
RESERVED_KWARGS: frozenset[str] = (
    frozenset(_RAW_RESERVED_KWARGS) if _RAW_RESERVED_KWARGS is not None else _FALLBACK_RESERVED_KWARGS
)

_DEPENDENCY_KWARG_CLS = getattr(litestar_params, "DependencyKwarg", None)
DEPENDENCY_KWARG_TYPES: tuple[type[Any], ...] = (_DEPENDENCY_KWARG_CLS,) if _DEPENDENCY_KWARG_CLS is not None else ()
_RAW_DI_DEPENDENCY = getattr(litestar_di, "Dependency", None)
DI_DEPENDENCY_BASE: type[Any] = (
    _RAW_DI_DEPENDENCY if HAS_PROVIDER and isinstance(_RAW_DI_DEPENDENCY, type) else _SlottedDependencyBase
)

_PROVIDE_CLS: type[Any] | None = getattr(litestar_di, "Provide", None)
_PROVIDER_CLS: type[Any] | None = getattr(litestar_di, "Provider", None)
PROVIDER_CLASSES: tuple[type[Any], ...] = tuple(cls for cls in (_PROVIDE_CLS, _PROVIDER_CLS) if cls is not None)
TYPE_DEPENDENCY_CLASS: Any = getattr(litestar_di, "TypeDependency", None)
V3_HANDLER_DISPATCH_ATTRS: tuple[str, ...] = (
    "_injection_setup",
    "_create_di_request_context",
    "_create_di_handler_context",
    "_validate_guard_request_parameters",
    "_validate_request_parameters",
    "_fn_injection_target",
    "_fn_seed_parameters",
)


def create_default_memory_store(
    *, max_size: int = DEFAULT_MEMORY_STORE_MAX_SIZE, max_entries: int = DEFAULT_MEMORY_STORE_MAX_ENTRIES
) -> MemoryStore:
    """Create a fallback ``MemoryStore`` with explicit bounds when supported by Litestar.

    Args:
        max_size: Maximum total stored byte size on Litestar 3 ``MemoryStore``.
        max_entries: Maximum entry count on Litestar 3 ``MemoryStore``.

    Returns:
        Configured ``MemoryStore`` instance.
    """
    if HAS_BOUNDED_MEMORY_STORE:
        return cast("MemoryStore", cast("Any", MemoryStore)(max_size=max_size, max_entries=max_entries))
    return MemoryStore()


def get_app_dependency_scope(app_config: "AppConfig | Any") -> str:
    """Return the application dependency scope name configured on ``app_config``.

    Args:
        app_config: Litestar ``AppConfig`` passed to ``on_app_init``.

    Returns:
        ``"app"`` when present in ``app_config.dependency_scopes`` or when
        ``dependency_scopes`` is empty/unset, otherwise ``str(app_config.dependency_scopes[0])``.
    """
    dependency_scopes = getattr(app_config, "dependency_scopes", None)
    if dependency_scopes:
        if "app" in dependency_scopes:
            return "app"
        return str(dependency_scopes[0])
    return "app"


def has_single_plugin(app_config: "AppConfig | Any", plugin_cls: type[Any]) -> bool:
    """Return ``True`` when ``app_config.plugins`` holds at most one instance of ``plugin_cls``."""
    plugins = getattr(app_config, "plugins", ()) or ()
    return sum(1 for plugin in plugins if isinstance(plugin, plugin_cls)) <= 1


def make_provider(
    fn: Callable[..., Any],
    *,
    key: Any = None,
    scope: str = "app",
    sync_to_thread: bool | None = None,
    use_cache: bool | None = None,
) -> Any:
    """Construct a Litestar 3 ``Provider`` or Litestar 2 ``Provide`` wrapper for ``fn``.

    Args:
        fn: Dependency factory callable.
        key: Explicit dependency key required when storing a ``Provider`` in a mapping.
        scope: Lifetime scope on Litestar 3 (for example ``"app"`` or ``"handler"``).
        sync_to_thread: Threadpool execution flag for synchronous callables.
        use_cache: Explicit Litestar 2 ``Provide(use_cache=...)`` flag. Defaults to ``False``.

    Returns:
        A configured ``Provider`` on Litestar 3 or ``Provide`` on Litestar 2.
    """
    if _PROVIDER_CLS is not None:
        kwargs: dict[str, Any] = {"scope": scope}
        if key is not None:
            kwargs["key"] = key
        if sync_to_thread is not None:
            kwargs["sync_to_thread"] = sync_to_thread
        return _PROVIDER_CLS(fn, **kwargs)
    if _PROVIDE_CLS is None:
        msg = "Litestar DI provider class is unavailable"
        raise RuntimeError(msg)
    provide_kwargs: dict[str, Any] = {"use_cache": bool(use_cache) if use_cache is not None else False}
    if sync_to_thread is not None:
        provide_kwargs["sync_to_thread"] = sync_to_thread
    return _PROVIDE_CLS(fn, **provide_kwargs)


def register_provider(
    app_config: "AppConfig | Any",
    *,
    name: str,
    factory: Callable[..., Any],
    dep_type: type[Any] | None = None,
    scope: str | None = None,
    sync_to_thread: bool | None = None,
    use_cache: bool | None = None,
) -> None:
    """Register a dependency provider on ``app_config`` without overwriting user entries.

    Registers the provider under ``name`` on both Litestar 2 and Litestar 3, and
    additionally registers it under ``dep_type`` on Litestar 3 when supplied.

    Args:
        app_config: Litestar ``AppConfig`` instance.
        name: String dependency name.
        factory: Dependency factory callable.
        dep_type: Optional Python type key registered alongside ``name`` on Litestar 3.
        scope: Dependency lifetime scope on Litestar 3. Defaults to
            ``get_app_dependency_scope(app_config)``.
        sync_to_thread: Optional threadpool flag for synchronous providers.
        use_cache: Optional Litestar 2 ``Provide(use_cache=...)`` flag.
    """
    effective_scope = scope if scope is not None else get_app_dependency_scope(app_config)
    user_supplied_name = _has_dependency(app_config, name)
    named_provider = make_provider(
        factory, key=name, scope=effective_scope, sync_to_thread=sync_to_thread, use_cache=use_cache
    )
    _setdefault_dependency(app_config, name, named_provider)

    if HAS_PROVIDER and dep_type is not None:
        alias_scope = "handler" if user_supplied_name else effective_scope
        typed_provider = _build_type_alias_provider(named_key=name, target_type=dep_type, scope=alias_scope)
        _setdefault_dependency(app_config, dep_type, typed_provider)


def register_typed_provider(
    app_config: "AppConfig | Any",
    *,
    dep_type: type[Any],
    factory: Callable[..., Any],
    scope: str | None = None,
    sync_to_thread: bool | None = None,
) -> bool:
    """Register a type-keyed ``Provider`` on ``app_config`` on Litestar 3 without overwriting user entries.

    Args:
        app_config: Litestar ``AppConfig`` instance.
        dep_type: Python type used as the provider key on Litestar 3.
        factory: Dependency factory callable.
        scope: Dependency lifetime scope. Defaults to ``get_app_dependency_scope(app_config)``.
        sync_to_thread: Optional threadpool flag for synchronous providers.

    Returns:
        ``True`` when running on Litestar 3 and registration was attempted, otherwise ``False``.
    """
    if not HAS_PROVIDER:
        return False
    effective_scope = scope if scope is not None else get_app_dependency_scope(app_config)
    typed_provider = make_provider(factory, key=dep_type, scope=effective_scope, sync_to_thread=sync_to_thread)
    _setdefault_dependency(app_config, dep_type, typed_provider)
    return True


def is_provider(obj: Any) -> bool:
    """Return whether ``obj`` is a Litestar ``Provide`` or ``Provider`` wrapper.

    Args:
        obj: Candidate object to inspect.

    Returns:
        ``True`` when ``obj`` is an instance of ``Provide`` or ``Provider``.
    """
    return bool(PROVIDER_CLASSES) and isinstance(obj, PROVIDER_CLASSES)


def unwrap_provider_callable(provider: Any) -> Callable[..., Any] | None:
    """Extract the underlying dependency callable from ``Provider``, ``Provide``, or a callable.

    Litestar 3 ``Provider`` stores its callable on ``.fn`` while Litestar 2
    ``Provide`` stores it on ``.dependency``.

    Args:
        provider: ``Provider``, ``Provide``, or bare callable.

    Returns:
        The unwrapped callable, or ``None`` if none could be extracted.
    """
    if provider is None:
        return None
    fn = getattr(provider, "fn", None)
    if callable(fn):
        return cast("Callable[..., Any]", fn)
    dep = getattr(provider, "dependency", None)
    if callable(dep):
        return cast("Callable[..., Any]", dep)
    if callable(provider) and not is_provider(provider):
        return cast("Callable[..., Any]", provider)
    return None


def get_provider_sync_to_thread(provider: Any) -> bool | None:
    """Read the ``sync_to_thread`` setting from a ``Provide`` or ``Provider`` object.

    Args:
        provider: ``Provide`` or ``Provider`` instance.

    Returns:
        Boolean ``sync_to_thread`` setting, or ``None`` when unset.
    """
    value = getattr(provider, "sync_to_thread", None)
    return value if isinstance(value, bool) else None


def resolve_handler_attr(handler: Any, attr: str, resolver_name: str, default: Any = None) -> Any:
    """Read a merged handler attribute on Litestar 3 or call ``resolver_name`` on Litestar 2.

    Args:
        handler: Litestar route handler instance.
        attr: Direct attribute name on Litestar 3 handlers.
        resolver_name: Legacy ``resolve_*`` method name on Litestar 2 handlers.
        default: Value returned when neither the attribute nor resolver yields a value.

    Returns:
        The resolved attribute value or ``default``.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        resolver = getattr(handler, resolver_name, None)
        if callable(resolver):
            return resolver()
    value = getattr(handler, attr, Empty)
    if value is not Empty:
        return value
    resolver = getattr(handler, resolver_name, None)
    if callable(resolver):
        return resolver()
    return default


def resolve_handler_dependencies(handler: Any) -> dict[Any, Any]:
    """Return merged handler dependencies without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Shallow copy of the handler's resolved dependencies mapping.
    """
    deps = resolve_handler_attr(handler, "dependencies", "resolve_dependencies", default={})
    return dict(deps) if isinstance(deps, Mapping) else {}


def resolve_handler_guards(handler: Any) -> tuple["Guard", ...]:
    """Return merged handler guards without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Tuple of guard callables configured for ``handler``.
    """
    guards = resolve_handler_attr(handler, "guards", "resolve_guards", default=())
    return tuple(guards) if guards else ()


def resolve_handler_exception_handlers(handler: Any) -> "ExceptionHandlersMap":
    """Return merged exception handlers without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Shallow copy of the handler's exception handlers mapping.
    """
    handlers = resolve_handler_attr(handler, "exception_handlers", "resolve_exception_handlers", default={})
    return cast("ExceptionHandlersMap", dict(handlers) if isinstance(handlers, Mapping) else {})


def resolve_handler_type_encoders(handler: Any) -> "TypeEncodersMap":
    """Return merged ``type_encoders`` without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Shallow copy of the handler's type encoders mapping.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        resolver = getattr(handler, "resolve_type_encoders", None)
        if callable(resolver):
            resolved = resolver()
            return cast("TypeEncodersMap", dict(resolved) if isinstance(resolved, Mapping) else {})
    encoders = getattr(handler, "type_encoders", Empty)
    if encoders is None:
        return {}
    if isinstance(encoders, Mapping):
        return cast("TypeEncodersMap", dict(encoders))
    resolver = getattr(handler, "resolve_type_encoders", None)
    if callable(resolver):
        resolved = resolver()
        return cast("TypeEncodersMap", dict(resolved) if isinstance(resolved, Mapping) else {})
    return {}


def resolve_handler_tags(handler: Any) -> set[str]:
    """Return merged route tag strings without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Set of string tag names associated with ``handler``.
    """
    tags = resolve_handler_attr(handler, "tags", "resolve_tags", default=())
    return {str(tag) for tag in (tags or ())}


def resolve_handler_signature_namespace(handler: Any) -> dict[str, Any]:
    """Return merged ``signature_namespace`` without triggering Litestar 3 deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Shallow copy of the handler's signature namespace dictionary.
    """
    ns = resolve_handler_attr(handler, "signature_namespace", "resolve_signature_namespace", default={})
    return dict(ns) if isinstance(ns, Mapping) else {}


def resolve_handler_layered_parameters(handler: Any) -> dict[str, Any]:
    """Return layered parameters declared above ``handler`` across Litestar 2 and 3.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Mapping of parameter names to ``FieldDefinition`` instances.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        resolver = getattr(handler, "resolve_layered_parameters", None)
        if callable(resolver):
            resolved = resolver()
            return dict(resolved) if isinstance(resolved, Mapping) else {}
    param_defs = getattr(handler, "parameter_field_definitions", Empty)
    if param_defs is not Empty and isinstance(param_defs, Mapping):
        return dict(param_defs)
    resolver = getattr(handler, "resolve_layered_parameters", None)
    if callable(resolver):
        resolved = resolver()
        return dict(resolved) if isinstance(resolved, Mapping) else {}
    return {}


def resolve_handler_request_class(handler: Any) -> type[Request[Any, Any, Any]]:
    """Return the resolved ``request_class`` for ``handler``, defaulting to ``Request``.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved ``Request`` subclass configured on the handler or application.
    """
    request_cls = resolve_handler_attr(handler, "request_class", "resolve_request_class", default=Request)
    if isinstance(request_cls, type) and issubclass(request_cls, Request):
        return request_cls
    return Request


def resolve_handler_data_dto(handler: Any) -> "type[AbstractDTO[Any]] | None":
    """Return the resolved input ``data_dto`` for ``handler`` without deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved ``AbstractDTO`` subclass or ``None`` if unset or unregistered.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        if find_owning_app(handler) is not None:
            resolver = getattr(handler, "resolve_data_dto", None)
            if callable(resolver):
                return cast("type[AbstractDTO[Any]] | None", resolver())
        raw_v2_dto = getattr(handler, "dto", Empty)
        return None if raw_v2_dto is Empty else cast("type[AbstractDTO[Any]] | None", raw_v2_dto)
    raw_dto = getattr(handler, "_dto", Empty)
    if raw_dto is Empty:
        raw_dto = getattr(handler, "dto", Empty)
    if raw_dto is Empty:
        return None
    return cast("type[AbstractDTO[Any]] | None", raw_dto)


def resolve_handler_return_dto(handler: Any) -> "type[AbstractDTO[Any]] | None":
    """Return the resolved ``return_dto`` for ``handler`` without deprecation warnings.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved ``AbstractDTO`` subclass or ``None`` if unset or unregistered.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        if find_owning_app(handler) is not None:
            resolver = getattr(handler, "resolve_return_dto", None)
            if callable(resolver):
                return cast("type[AbstractDTO[Any]] | None", resolver())
        raw_v2_dto = getattr(handler, "return_dto", Empty)
        return None if raw_v2_dto is Empty else cast("type[AbstractDTO[Any]] | None", raw_v2_dto)
    raw_dto = getattr(handler, "_return_dto", Empty)
    if raw_dto is Empty:
        raw_dto = getattr(handler, "return_dto", Empty)
    if raw_dto is Empty:
        return None
    return cast("type[AbstractDTO[Any]] | None", raw_dto)


def resolve_handler_before_request(handler: Any) -> Any:
    """Return the resolved ``before_request`` hook for ``handler``.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved async ``before_request`` hook callable, or ``None``.
    """
    if HAS_OWNERSHIP_LAYERS and hasattr(handler, "ownership_layers"):
        resolver = getattr(handler, "resolve_before_request", None)
        if callable(resolver):
            return resolver()
    resolved = getattr(handler, "_resolved_before_request", Empty)
    if resolved is not Empty:
        return resolved
    return getattr(handler, "before_request", None)


def resolve_handler_after_request(handler: Any) -> Any:
    """Return the resolved ``after_request`` hook for ``handler``.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved async ``after_request`` hook callable, or ``None``.
    """
    return resolve_handler_attr(handler, "after_request", "resolve_after_request", default=None)


def resolve_handler_after_response(handler: Any) -> Any:
    """Return the resolved ``after_response`` hook for ``handler``.

    Args:
        handler: Litestar route handler instance.

    Returns:
        Resolved async ``after_response`` hook callable, or ``None``.
    """
    return resolve_handler_attr(handler, "after_response", "resolve_after_response", default=None)


def get_handler_body_field(handler: Any) -> Any | None:
    """Return the request body ``FieldDefinition`` for ``handler`` across Litestar 2 and 3.

    On Litestar 3, reads ``handler.parsed_data_field`` (which supports custom
    parameter names marked with ``JSONBody`` or ``Body``). Falls back to looking
    up ``"data"`` in ``handler.parsed_fn_signature.parameters`` on Litestar 2 or
    when ``parsed_data_field`` is unset.

    Args:
        handler: Litestar route handler instance.

    Returns:
        The body ``FieldDefinition`` when present, otherwise ``None``.
    """
    parsed_data = getattr(handler, "parsed_data_field", None)
    if parsed_data is not None:
        return parsed_data
    try:
        params = handler.parsed_fn_signature.parameters
    except (AttributeError, TypeError, ValueError):
        return None
    if isinstance(params, Mapping):
        return params.get("data")
    return None


def bind_owning_app(handler: Any, app: Litestar) -> bool:
    """Record the owning ``Litestar`` instance on ``handler.opt`` on Litestar 3.

    No-op on Litestar 2 where ``ownership_layers`` already identifies the app.

    Args:
        handler: Litestar route handler instance.
        app: Owning ``Litestar`` application instance.

    Returns:
        ``True`` when the bound app on ``handler.opt`` changed (callers should
        evict cached schemas for ``handler``), otherwise ``False``.
    """
    if HAS_OWNERSHIP_LAYERS:
        return False
    opt = getattr(handler, "opt", None)
    if not isinstance(opt, MutableMapping):
        return False
    previous = opt.get("_mcp_owning_app")
    if previous is app:
        return False
    opt["_mcp_owning_app"] = app
    return True


def find_owning_app(handler: Any) -> Litestar | None:
    """Find the owning ``Litestar`` instance via ``ownership_layers`` (v2) or ``handler.opt`` (v3).

    Args:
        handler: Litestar route handler instance.

    Returns:
        The owning ``Litestar`` application instance, or ``None``.
    """
    if not HAS_OWNERSHIP_LAYERS:
        opt = getattr(handler, "opt", None)
        bound = opt.get("_mcp_owning_app") if isinstance(opt, Mapping) else None
        return bound if isinstance(bound, Litestar) else None
    layers = getattr(handler, "ownership_layers", None)
    if not layers:
        return None
    for layer in layers:
        if isinstance(layer, Litestar):
            return layer
    return None


def iter_child_handlers(entry: Any) -> Iterator[Any]:
    """Yield route handlers, controllers, or nested routers owned by ``entry``.

    Handles Litestar 3 ``Router.route_handlers`` as well as Litestar 2
    ``Router.routes`` and ``HTTPRoute`` / ``BaseRoute`` containers.

    Args:
        entry: A ``Router``, ``BaseRoute``, ``Controller`` class, or route handler.

    Yields:
        Child route handler or controller entries.
    """
    if isinstance(entry, Router):
        router_handlers = getattr(entry, "route_handlers", None)
        if router_handlers is not None:
            for child in router_handlers:
                if isinstance(child, Router):
                    yield from iter_child_handlers(child)
                else:
                    yield child
            return
        for route in getattr(entry, "routes", ()):
            yield from iter_child_handlers(route)
        return

    route_handlers = getattr(entry, "route_handlers", None)
    if route_handlers is not None and not isinstance(entry, type):
        for child in route_handlers:
            if isinstance(child, Router):
                yield from iter_child_handlers(child)
            else:
                yield child
        return

    route_handler = getattr(entry, "route_handler", None)
    if route_handler is not None:
        yield route_handler
        return

    yield entry


def iter_route_paths(entries: Iterable[Any], prefix: str = "") -> Iterator[str]:
    """Yield combined route paths across ``entries`` for both Litestar 2 and Litestar 3.

    Args:
        entries: Sequence of route handlers, ``Controller`` subclasses, ``Router``
            instances, or compiled ``BaseRoute`` instances.
        prefix: Optional ancestor path prefix.

    Yields:
        Normalized route path strings.
    """
    for entry in entries:
        if isinstance(entry, Router):
            router_path = getattr(entry, "path", "")
            router_prefix = _join_route_path(prefix, router_path if isinstance(router_path, str) else "")
            router_handlers = getattr(entry, "route_handlers", None)
            if router_handlers is not None:
                yield from iter_route_paths(router_handlers, router_prefix)
            else:
                for route in getattr(entry, "routes", ()):
                    route_path = getattr(route, "path", None)
                    if isinstance(route_path, str):
                        yield _join_route_path(prefix, route_path)
            continue

        if isinstance(entry, type) and issubclass(entry, Controller):
            ctrl_path = getattr(entry, "path", "")
            ctrl_prefix = _join_route_path(prefix, ctrl_path if isinstance(ctrl_path, str) else "")
            for _, member in inspect.getmembers_static(entry):
                if isinstance(member, BaseRouteHandler):
                    for path in member.paths:
                        yield _join_route_path(ctrl_prefix, path)
            continue

        if isinstance(entry, BaseRouteHandler):
            for path in entry.paths:
                yield _join_route_path(prefix, path)
            continue

        if isinstance(entry, HTTPRoute) or hasattr(entry, "path"):
            route_path = getattr(entry, "path", None)
            if isinstance(route_path, str):
                yield _join_route_path(prefix, route_path)


def handler_to_response(handler: Any, app: Any, data: Any, request: Any) -> Awaitable[Any]:
    """Invoke ``handler.to_response`` with the Litestar 2 or Litestar 3 signature.

    Args:
        handler: Litestar ``HTTPRouteHandler`` instance.
        app: Active ``Litestar`` application instance (passed on Litestar 2 only).
        data: Return value from the route handler callable.
        request: Active ``Request`` instance.

    Returns:
        Awaitable yielding the Litestar ASGI response callable.
    """
    if HAS_V3_TO_RESPONSE:
        return cast("Awaitable[Any]", handler.to_response(data=data, request=request))
    return cast("Awaitable[Any]", handler.to_response(app=app, data=data, request=request))


def response_to_asgi_response(response: Response[Any], request: Any, **kwargs: Any) -> ASGIResponse:
    """Invoke ``response.to_asgi_response`` with the Litestar 2 or Litestar 3 signature.

    Args:
        response: Litestar ``Response`` instance.
        request: Active ``Request`` instance.
        **kwargs: Additional keyword arguments forwarded to ``to_asgi_response``.

    Returns:
        Rendered ``ASGIResponse`` instance.
    """
    fn: Callable[..., Any] = cast("Any", response).to_asgi_response
    if HAS_V3_RESPONSE:
        return cast("ASGIResponse", fn(request=request, **kwargs))
    return cast("ASGIResponse", fn(app=None, request=request, **kwargs))


def channels_plugin_supports_channel(plugin: Any, channel: str) -> bool:
    """Return whether ``ChannelsPlugin`` accepts ``channel``, checking public attributes first.

    Args:
        plugin: ``ChannelsPlugin`` instance.
        channel: Broker channel name to check.

    Returns:
        ``True`` if arbitrary channels are enabled or ``channel`` is declared.
    """
    if getattr(plugin, "arbitrary_channels_allowed", False) or getattr(plugin, "_arbitrary_channels_allowed", False):
        return True
    for attr_name in ("declared_channels", "channels", "_channels"):
        configured = getattr(plugin, attr_name, None)
        if configured is not None and channel in configured:
            return True
    return False


def _build_type_alias_provider(*, named_key: str, target_type: type[Any], scope: str) -> Any:
    dependency_fn: Any = litestar_di.Dependency
    provider_cls: Any = _PROVIDER_CLS
    target_any: Any = target_type
    value_annotation = Annotated[target_any, dependency_fn(key=named_key, kind="named")]

    def provide_by_type(value: Any) -> Any:
        return value

    setattr(
        provide_by_type,
        "__signature__",
        inspect.Signature(
            parameters=[
                inspect.Parameter("value", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=value_annotation)
            ],
            return_annotation=target_type,
        ),
    )
    provide_by_type.__annotations__ = {"value": value_annotation, "return": target_type}
    return provider_cls(provide_by_type, key=target_type, kind="type", scope=scope, sync_to_thread=False)


def _has_dependency(app_config: Any, key: Any) -> bool:
    deps: Any = app_config.dependencies
    if deps is None:
        return False
    if isinstance(deps, Mapping):
        return key in deps or any(getattr(val, "key", None) == key for val in deps.values())
    if isinstance(deps, Sequence) and not isinstance(deps, (str, bytes)):
        return any(getattr(val, "key", None) == key for val in deps)
    return False


def _setdefault_dependency(app_config: Any, key: Any, provider: Any) -> None:
    """Insert ``provider`` into ``app_config.dependencies`` when ``key`` is absent."""
    deps: Any = app_config.dependencies
    if deps is None:
        cast("Any", app_config).dependencies = {key: provider}
        return
    if _has_dependency(app_config, key):
        return
    if isinstance(deps, Mapping):
        if isinstance(deps, MutableMapping):
            deps[key] = provider
        else:
            cast("Any", app_config).dependencies = {**deps, key: provider}
        return
    if isinstance(deps, Sequence) and not isinstance(deps, (str, bytes)):
        if isinstance(deps, list):
            deps.append(provider)
        else:
            cast("Any", app_config).dependencies = [*deps, provider]


def _join_route_path(prefix: str, path: str) -> str:
    """Join two URL path fragments into a normalized leading-slash path."""
    left = prefix.rstrip("/")
    right = path.lstrip("/")
    if not left and not right:
        return "/"
    if not right:
        return left if left.startswith("/") else f"/{left}"
    combined = f"{left}/{right}"
    return combined if combined.startswith("/") else f"/{combined}"


def is_di_shutdown_error(exc: BaseException) -> bool:
    """Return whether ``exc`` indicates Litestar 3 DI context teardown during app shutdown.

    Args:
        exc: Exception caught while draining or cancelling background tasks/streams.

    Returns:
        ``True`` if ``exc`` is ``DIContextClosedError``, ``DIScopeError``, or the
        Litestar 3 inactive-lifespan ``RuntimeError``.
    """
    di_exc_types = _get_di_shutdown_exception_types()
    if di_exc_types and isinstance(exc, di_exc_types):
        return True
    return isinstance(exc, RuntimeError) and "lifespan of the app is not running" in str(exc)


def _get_di_shutdown_exception_types() -> tuple[type[BaseException], ...]:
    """Resolve Litestar 3 DI shutdown exception classes when available."""
    try:
        di_exceptions = importlib.import_module("litestar.di.exceptions")
    except ImportError:
        return ()
    types: list[type[BaseException]] = []
    for name in ("DIContextClosedError", "DIScopeError"):
        cls = getattr(di_exceptions, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            types.append(cls)
    return tuple(types)


def prepare_dynamic_handlers(handler: Any, app: Litestar) -> list[tuple[BaseRouteHandler, dict[str, Any]]]:
    """Finalize a dynamic handler for internal MCP dispatch without calling ``app.register()``.

    On Litestar 2, delegates to ``litestar_mcp._v2.prepare_dynamic_handlers``.
    On Litestar 3, merges the handler against ``app`` (and any enclosing
    ``Router``/``Controller`` layers) and runs ``on_registration`` against a
    detached ``HTTPRoute`` without modifying ``app.routes``.

    Args:
        handler: Route handler, ``Controller`` subclass, or ``Router`` registered after init.
        app: Owning ``Litestar`` application instance.

    Returns:
        List of ``(prepared_handler, path_parameters)`` pairs ready for internal dispatch.
    """
    if HAS_OWNERSHIP_LAYERS:
        v2_mod = import_v2_module()
        return cast("list[tuple[BaseRouteHandler, dict[str, Any]]]", v2_mod.prepare_dynamic_handlers(handler, app))

    prepared: list[tuple[BaseRouteHandler, dict[str, Any]]] = []
    for raw_handler, layers in _iter_v3_dynamic_handlers(handler, [app]):
        merge_fn = getattr(raw_handler, "merge", None)
        merged: BaseRouteHandler = cast("BaseRouteHandler", merge_fn(*layers)) if callable(merge_fn) else raw_handler
        paths = getattr(merged, "paths", None) or ("/",)
        first_path = next(iter(paths), "/")
        route = HTTPRoute(path=first_path, route_handlers=[cast("HTTPRouteHandler", merged)])
        cast("Any", merged).on_registration(route=route, app=app)
        prepared.append((merged, dict(getattr(route, "path_parameters", {}))))
    return prepared


def _iter_v3_dynamic_handlers(entry: Any, bases: list[Any]) -> Iterator[tuple[BaseRouteHandler, list[Any]]]:
    """Yield ``(route_handler, ancestor_layers)`` for Litestar 3 dynamic handler finalization."""
    if isinstance(entry, type) and issubclass(entry, Controller):
        controller_instance = cast("Any", entry)()
        as_router = getattr(controller_instance, "as_router", None)
        if callable(as_router):
            entry = as_router()
        else:
            for item in controller_instance.get_route_handlers():
                if isinstance(item, BaseRouteHandler):
                    yield item, bases
            return

    if isinstance(entry, Router):
        router_handlers = getattr(entry, "route_handlers", ())
        next_bases = [entry, *bases]
        for child in router_handlers:
            yield from _iter_v3_dynamic_handlers(child, next_bases)
        return

    if isinstance(entry, BaseRouteHandler):
        yield entry, bases


async def _resolve_v3_app_context(app: Litestar, stack: "AsyncExitStack") -> Any:
    """Return ``app.dependency_context`` or enter an ephemeral app ``DIContext`` on ``stack``."""
    app_context = getattr(app, "dependency_context", None)
    if app_context is None and (registry := getattr(app, "dependency_registry", None)) is not None:
        di_mod = importlib.import_module("litestar.di")
        builtin_factory = getattr(app, "_builtin_provider_factory", None)
        app_seeds = getattr(builtin_factory, "app_seeds", ()) if builtin_factory is not None else ()
        app_context = await stack.enter_async_context(
            di_mod.DIContext(registry, seeds={seed.key: app for seed in app_seeds})
        )
    return app_context


def _prepare_v3_handler_setup(handler: Any, app: Litestar) -> tuple[Any, Any]:
    """Return ``(registered_handler, _injection_setup)`` finalizing an unregistered handler on demand."""
    setup = getattr(handler, "_injection_setup", None)
    if setup is None:
        prepared = prepare_dynamic_handlers(handler, app)
        if prepared:
            handler = prepared[0][0]
            setup = handler._injection_setup  # noqa: SLF001
    if setup is None:
        msg = f"Route handler {handler!r} is missing Litestar 3 DI registration state"
        raise RuntimeError(msg)
    return handler, setup


async def invoke_route_handler(
    handler: Any,
    app: Litestar,
    path_parameters: dict[str, Any],
    dispatch_request: Request[Any, Any, Any],
    stack: "AsyncExitStack",
    *,
    enforce_guards: Callable[[Any, Any], Awaitable[None]],
    run_before_request: Callable[[Any, Any], Awaitable[Any]],
) -> Any:
    """Invoke a route handler across Litestar 2 (``_v2.py``) and Litestar 3 (``DIContext``).

    On Litestar 2, lazily delegates to ``litestar_mcp._v2.invoke_route_handler``.
    On Litestar 3, mirrors ``ASGIRouter.__call__`` and ``HTTPRouteHandler.handle``
    so raw MCP content returns can be intercepted prior to ``to_response``.

    Args:
        handler: Litestar route handler instance.
        app: Owning ``Litestar`` application instance.
        path_parameters: Route path parameter definitions.
        dispatch_request: Synthesized Litestar ``Request`` for internal dispatch.
        stack: Async exit stack managing request/handler DI context cleanup.
        enforce_guards: Async callback enforcing resolved guards (used on Litestar 2).
        run_before_request: Async callback invoking non-app-level ``before_request``.

    Returns:
        Raw return value produced by ``before_request`` or the route handler callable.
    """
    if HAS_OWNERSHIP_LAYERS:
        v2_mod = import_v2_module()
        return await v2_mod.invoke_route_handler(
            handler,
            app,
            path_parameters,
            dispatch_request,
            stack,
            enforce_guards=enforce_guards,
            run_before_request=run_before_request,
        )

    handler, setup = _prepare_v3_handler_setup(handler, app)
    if setup.needs_request_context:
        app_context = await _resolve_v3_app_context(app, stack)
        await stack.enter_async_context(handler._create_di_request_context(app_context, dispatch_request.scope))  # noqa: SLF001

    validate_guard_params = handler._validate_guard_request_parameters  # noqa: SLF001
    seeds: dict[Any, Any] = await validate_guard_params(dispatch_request) if validate_guard_params else {}
    for key in setup.connection_seed_keys:
        seeds[key] = dispatch_request

    handler_context: Any = None
    if setup.fn_has_dependencies_to_resolve or setup.guards_take_dependencies:
        handler_context = await stack.enter_async_context(handler._create_di_handler_context(dispatch_request, seeds))  # noqa: SLF001

    if getattr(handler, "guards", None):
        await handler.authorize_connection(connection=dispatch_request)

    short_circuit = await run_before_request(handler, dispatch_request)
    if short_circuit is not Empty and short_circuit:
        return short_circuit

    validate_params = handler._validate_request_parameters  # noqa: SLF001
    if validate_params:
        values: dict[Any, Any] = await validate_params(dispatch_request)
        seeds.update(values)
        if handler_context is not None:
            handler_context.seed(values)

    if handler_context is not None and setup.fn_has_dependencies_to_resolve:
        kwargs = await handler_context.solve_arguments(handler._fn_injection_target)  # noqa: SLF001
    else:
        kwargs = {name: seeds[key] for name, key in handler._fn_seed_parameters}  # noqa: SLF001

    for user_dep_key in ("current_user", "user", "principal"):
        if user_dep_key in kwargs and kwargs[user_dep_key] is not None:
            if type(dispatch_request.scope.get("user")).__name__ == "PrincipalProxy":
                dispatch_request.scope["user"] = kwargs[user_dep_key]
            break

    if getattr(handler, "has_sync_callable", False):
        return handler.fn(**kwargs)
    return await handler.fn(**kwargs)


def import_v2_module() -> Any:
    """Lazily import ``litestar_mcp._v2`` when running Litestar 2 compatibility code paths.

    Returns:
        The imported ``litestar_mcp._v2`` module.
    """
    return importlib.import_module("litestar_mcp._v2")

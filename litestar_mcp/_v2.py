"""Lazily imported Litestar 2 compatibility helpers.

This module is imported only when running on Litestar 2.x (where
``BaseRouteHandler.ownership_layers`` and ``KwargsModel`` are present).
Litestar 3 never imports this module.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from litestar import Router
from litestar.handlers import BaseRouteHandler
from litestar.types import Empty
from litestar.utils.sync import ensure_async_callable

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from litestar import Litestar, Request

__all__ = ("invoke_route_handler", "prepare_dynamic_handlers")


def prepare_dynamic_handlers(handler: Any, app: "Litestar") -> list[tuple[BaseRouteHandler, dict[str, Any]]]:
    """Finalize a dynamic handler for internal MCP dispatch on Litestar 2 without ``app.register()``.

    Builds a detached ``Router`` whose ``owner`` points to ``app`` so
    ``ownership_layers`` resolves app-level dependencies, guards, type encoders,
    and exception handlers without mutating ``app.routes`` or ``app.asgi_router``.

    Args:
        handler: Route handler, ``Controller`` subclass, or ``Router`` registered after init.
        app: Owning ``Litestar`` application instance.

    Returns:
        List of ``(prepared_handler, path_parameters)`` tuples ready for MCP dispatch.
    """
    detached_router = Router(path="", route_handlers=[handler])
    detached_router.owner = app
    prepared: list[tuple[BaseRouteHandler, dict[str, Any]]] = []
    for route in detached_router.routes:
        route_path_params = dict(getattr(route, "path_parameters", {}))
        raw_handlers = getattr(route, "route_handlers", None)
        if isinstance(raw_handlers, (list, tuple)):
            candidates = [candidate for candidate in raw_handlers if isinstance(candidate, BaseRouteHandler)]
        else:
            single = getattr(route, "route_handler", None)
            candidates = [single] if isinstance(single, BaseRouteHandler) else []
        for candidate in candidates:
            candidate.on_registration(app=app)
            prepared.append((candidate, dict(route_path_params)))
    return prepared


async def invoke_route_handler(
    handler: Any,
    app: "Litestar",
    path_parameters: dict[str, Any],
    dispatch_request: "Request[Any, Any, Any]",
    stack: "AsyncExitStack",
    *,
    enforce_guards: Callable[[Any, Any], Awaitable[None]],
    run_before_request: Callable[[Any, Any], Awaitable[Any]],
) -> Any:
    """Invoke a Litestar 2 route handler through ``KwargsModel`` and ``signature_model``.

    Args:
        handler: Litestar 2 route handler instance.
        app: Owning ``Litestar`` application instance.
        path_parameters: Route path parameter definitions.
        dispatch_request: Synthesized Litestar ``Request`` for internal dispatch.
        stack: Async exit stack managing generator dependency cleanup.
        enforce_guards: Async callback enforcing resolved guards.
        run_before_request: Async callback invoking non-app-level ``before_request``.

    Returns:
        Raw return value produced by ``before_request`` or the route handler function.
    """
    del app
    await enforce_guards(handler, dispatch_request)

    short_circuit = await run_before_request(handler, dispatch_request)
    if short_circuit is not Empty and short_circuit:
        return short_circuit

    kwargs_model = handler.create_kwargs_model(path_parameters=path_parameters)
    kwargs = await kwargs_model.to_kwargs(connection=dispatch_request)
    if kwargs.get("data") is Empty:
        del kwargs["data"]
    cleanup_group = await kwargs_model.resolve_dependencies(dispatch_request, kwargs)
    await stack.enter_async_context(cleanup_group)
    for user_dep_key in ("current_user", "user", "principal"):
        if user_dep_key in kwargs and kwargs[user_dep_key] is not None:
            if type(dispatch_request.scope.get("user")).__name__ == "PrincipalProxy":
                dispatch_request.scope["user"] = kwargs[user_dep_key]
            break
    parsed_kwargs = handler.signature_model.parse_values_from_connection_kwargs(
        connection=dispatch_request,
        kwargs=kwargs,
    )
    handler_fn = ensure_async_callable(handler.fn)
    return await handler_fn(**parsed_kwargs)

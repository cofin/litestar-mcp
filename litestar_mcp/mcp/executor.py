"""Execute MCP tools through Litestar's full HTTP request-pipeline.

Each ``tools/call`` synthesizes a Litestar `Request` shaped like a real
HTTP request for the handler's declared route, then runs the framework's own
dispatch pipeline against it. Path params, query kwargs, ``data: StructT``
bodies, ``FromDishka[T]``, ``request: Request``, guards, dependencies,
``before_request`` / ``after_request`` / ``after_response``,
``after_exception`` observers, and ownership-layer ``exception_handlers`` all
work the way they would for a normal HTTP handler — no MCP-specific plumbing.

Response rendering delegates to `HTTPRouteHandler.to_response` + a
capture-send driver, so every Litestar feature baked into the ``to_response``
closure (``type_encoders``, ``response_class``, ``media_type``, cookies,
headers, ``after_request``) is picked up automatically. The JSON-RPC envelope
carries the decoded body and maps ``status_code >= 400`` to
``isError: true``; HTTP-only semantics (headers, cookies) are a documented
transport caveat.
"""

import inspect
import logging
import re
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlencode

from litestar import Litestar, Request
from litestar.connection import ASGIConnection
from litestar.datastructures import State
from litestar.exceptions import (
    HTTPException,
    ImproperlyConfiguredException,
    PermissionDeniedException,
    SerializationException,
)
from litestar.response import Response
from litestar.serialization import get_serializer
from litestar.types.empty import Empty

from litestar_mcp._compat import (
    HAS_OWNERSHIP_LAYERS,
    get_handler_body_field,
    handler_to_response,
    invoke_route_handler,
    prepare_dynamic_handlers,
    resolve_handler_after_response,
    resolve_handler_before_request,
    resolve_handler_exception_handlers,
    resolve_handler_guards,
    resolve_handler_request_class,
    resolve_handler_type_encoders,
)
from litestar_mcp.core.context import MCP_REQUEST_CONTEXT_STATE_KEY
from litestar_mcp.core.jsonrpc import JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.content import (
    _STRUCTURED_CONTENT_UNSET,
    MCPBlobResource,
    MCPInputRequiredResult,
    MCPResourceLink,
    MCPToolResult,
    is_content_block,
)
from litestar_mcp.utils.handler_signature import (
    get_advertised_handler_parameters,
    get_typed_tool_parameters,
    resolve_tool_argument_aliases,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from litestar.handlers.base import BaseRouteHandler
    from litestar.handlers.http_handlers.base import HTTPRouteHandler
    from litestar.types import Message, Receive, Scope, Send, TypeEncodersMap
    from litestar.types.internal_types import PathParameterDefinition

    from litestar_mcp.mcp.config import MCPConfig

__all__ = (
    "MCPHandlerResponse",
    "MCPPathParamCoercionError",
    "MCPToolErrorResult",
    "NotCallableInCLIContextError",
    "blank_http_scope",
    "execute_handler",
    "execute_handler_response",
    "execute_tool",
    "register_route_path_parameters",
    "require_internal_dispatch",
)

_logger = logging.getLogger(__name__)

_NON_JSON_STATUS = 500
_ERROR_STATUS_FLOOR = 400
_INTERNAL_DISPATCH_SCOPE_KEY = "litestar_mcp.internal_dispatch"
_TRANSIENT_INHERITED_STATE_KEYS = (
    "litestar_mcp.stream_state",
    _INTERNAL_DISPATCH_SCOPE_KEY,
)
_PATH_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")
_EXCLUDED_DISPATCH_HEADERS = frozenset(
    {b"content-encoding", b"content-length", b"content-type", b"host", b"transfer-encoding"}
)


class InternalDispatchOnlyError(PermissionDeniedException):
    """Exception raised when a route intended solely for internal MCP dispatch is accessed directly."""

    def __init__(self) -> None:
        """Initialize with fixed detail message."""
        super().__init__(detail="This route is only reachable through MCP dispatch")


def require_internal_dispatch(connection: "ASGIConnection[Any, Any, Any, Any]", _: "BaseRouteHandler") -> "None":
    """Reject direct HTTP access to routes that only serve MCP dispatch."""
    scope_state = connection.scope.get("state")
    if not (isinstance(scope_state, Mapping) and scope_state.get(_INTERNAL_DISPATCH_SCOPE_KEY)):
        raise InternalDispatchOnlyError


_TEXT_MEDIA_TYPES = {
    "application/javascript",
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
}


@dataclass(frozen=True, slots=True)
class MCPHandlerResponse:
    """Captured response from a Litestar handler dispatch."""

    content: "Any"
    """Decoded response payload (JSON value, UTF-8 text, raw bytes, or MCP content helper)."""
    status_code: "int"
    """HTTP status code emitted by the handler response."""
    body: "bytes"
    """Raw ASGI response body bytes."""
    media_type: "str"
    """Resolved MIME media type from the `content-type` response header."""
    explicit_response_media_type: "bool" = False
    """Whether an explicit HTTP `Response(..., media_type=...)` supplied the media type."""


class NotCallableInCLIContextError(ImproperlyConfiguredException):
    """Raised when a tool cannot be dispatched in stdio / CLI mode."""

    def __init__(self, handler_name: "str", reason: "str") -> "None":
        """Initialize the exception.

        Args:
            handler_name: Name of the handler that cannot be called.
            reason: Human-readable explanation.
        """
        super().__init__(f"Tool '{handler_name}' cannot be called from the CLI: {reason}")


class MCPPathParamCoercionError(ValueError):
    """Raised when a typed path parameter cannot be coerced from its raw value.

    Mirrors the failure mode Litestar's HTTP router surfaces when a URL
    segment fails its declared parser (``{wid:uuid}`` with ``"not-a-uuid"``).
    The MCP executor catches this so the JSON-RPC blanket catch can report a
    structured error that names the offending argument.
    """

    name: str
    """Name of the path parameter that failed parser coercion."""
    raw: Any
    """Raw argument value supplied in the `tools/call` payload."""

    def __init__(self, name: "str", raw: "Any", cause: "Exception") -> "None":
        """Initialize the error.

        Args:
            name: Name of the path parameter that failed to coerce.
            raw: The raw value passed in the ``tools/call`` arguments.
            cause: Underlying parser exception.
        """
        super().__init__(f"Invalid value for path parameter {name!r}: {raw!r} ({cause})")
        self.name = name
        self.raw = raw


class MCPToolErrorResult(Exception):  # noqa: N818
    """Carries a ``4xx``/``5xx`` tool-call payload from executor to route layer.

    Raised when ``handler.to_response`` produces a ``status_code >= 400`` or
    when an ``exception_handlers`` dispatch resolves to an error response.
    The JSON-RPC route layer catches this and maps it to ``isError: true`` in
    the ``tools/call`` result.
    """

    content: Any
    """Decoded error response body produced by the Litestar handler or exception handler."""
    status_code: int
    """HTTP status code (`>= 400`) returned by the handler pipeline."""

    def __init__(self, content: "Any", *, status_code: "int" = 500) -> "None":
        """Initialize with the already-rendered JSON-RPC content payload.

        Args:
            content: Decoded response body (typically a ``dict``).
            status_code: HTTP status code from the handler response.
        """
        super().__init__("MCP tool returned error response")
        self.content = content
        self.status_code = status_code

    @property
    def is_client_error(self) -> "bool":
        """``True`` when the status code is in the 4xx range."""
        return 400 <= self.status_code < 500  # noqa: PLR2004


async def execute_tool(
    handler: "BaseRouteHandler",
    app: "Litestar",
    tool_args: "dict[str, Any]",
    *,
    request: "Request[Any, Any, Any] | None" = None,
    config: "MCPConfig | None" = None,
    tool_name: "str | None" = None,
    mcp_context: "Any | None" = None,
) -> "Any":
    """Execute an MCP tool handler through Litestar's full HTTP pipeline.

    Runs, in order:

    1. Guards from every ownership layer (app → router → controller → handler).
    2. ``before_request`` (closest-wins). A truthy return short-circuits the
       handler; a falsy return (``None`` / ``""`` / ``0`` / ``[]`` / ``{}``)
       falls through to normal dispatch.
    3. ``create_kwargs_model`` → ``to_kwargs`` → ``resolve_dependencies`` →
       ``parse_values_from_connection_kwargs`` → ``handler.fn(**parsed)``
       (skipped on short-circuit).
    4. ``handler.to_response(...)`` + capture-send — this is where
       ``after_request``, ``type_encoders``, response-class selection, and
       media-type negotiation happen.
    5. On any raised exception: app-level ``after_exception`` observers fire
       (observer failures are logged and swallowed), then
       ``handler.resolve_exception_handlers()`` is walked MRO-style. A
       matching handler's returned `Response` renders in-place; if
       no handler matches, the exception propagates to the route layer's
       JSON-RPC blanket catch.
    6. ``after_response`` (closest-wins) fires in ``finally``, exactly once,
       on every path — success, short-circuit, guard failure, exception.

    Transport caveat: JSON-RPC has no HTTP semantics, so response headers and
    cookies set in ``after_request`` or by the response class are silently
    dropped. ``status_code >= 400`` maps to ``isError: true``.

    Args:
        handler: The MCP-tool-marked route handler.
        app: The running Litestar application.
        tool_args: Arguments from the MCP ``tools/call`` request; routed
            into path / query / body based on the handler's signature.
        request: Inbound `litestar.Request` in HTTP mode, ``None``
            for CLI / stdio invocations.
        config: MCP plugin configuration. When supplied with ``tool_name``,
            tool-call observability callbacks are invoked around dispatch.
        tool_name: MCP tool name for callback payloads. Omit for resources,
            prompts, CLI calls, and other non-``tools/call`` dispatch.
        mcp_context: Optional active ``MCPRequestContext`` bound into the
            synthesized request's ``scope["state"]`` for DI and confirmation helpers.

    Returns:
        The decoded response body for success paths.

    Raises:
        MCPToolErrorResult: When the handler pipeline or an exception handler
            renders ``status_code >= 400``. The ``content`` attribute carries
            the already-rendered payload for the JSON-RPC route layer.
    """
    path_parameters = _find_route_path_parameters(app, handler)
    started_at: float | None = None
    response: MCPHandlerResponse

    dispatch_request: Request[Any, Any, Any] | None = None

    async def run_after_tool_call(*, result: "Any", exception: "Exception | None") -> "None":
        if dispatch_request is not None and started_at is not None:
            await _run_after_tool_call(
                config,
                tool_name,
                tool_args,
                dispatch_request,
                result=result,
                exception=exception,
                duration=perf_counter() - started_at,
            )

    try:
        async with AsyncExitStack() as stack:
            base_scope: dict[str, Any] | None = cast("dict[str, Any]", request.scope) if request is not None else None
            dispatch_scope, receive = _build_dispatch_scope(
                handler,
                tool_args,
                base_scope=base_scope,
                app=app,
                path_parameters=path_parameters,
                mcp_context=mcp_context,
            )
            request_cls = resolve_handler_request_class(handler)
            dispatch_request = request_cls(
                cast("Any", dispatch_scope),
                receive=cast("Any", receive),
            )

            await _run_before_tool_call(config, tool_name, tool_args, dispatch_request)
            started_at = perf_counter()

            response = await _run_handler_pipeline(
                handler,
                app,
                path_parameters,
                dispatch_request,
                stack,
            )
    except Exception as exc:
        await run_after_tool_call(result=None, exception=exc)
        raise

    if response.status_code >= _ERROR_STATUS_FLOOR:
        error_result = MCPToolErrorResult(response.content, status_code=response.status_code)
        await run_after_tool_call(result=None, exception=error_result)
        raise error_result
    await run_after_tool_call(result=response.content, exception=None)
    return response.content


async def execute_handler_response(
    handler: "BaseRouteHandler",
    app: "Litestar",
    tool_args: "dict[str, Any]",
    *,
    request: "Request[Any, Any, Any] | None" = None,
    mcp_context: "Any | None" = None,
) -> "MCPHandlerResponse":
    """Execute a handler and return raw response bytes plus decoded content."""
    path_parameters = _find_route_path_parameters(app, handler)
    async with AsyncExitStack() as stack:
        base_scope: dict[str, Any] | None = cast("dict[str, Any]", request.scope) if request is not None else None
        dispatch_scope, receive = _build_dispatch_scope(
            handler,
            tool_args,
            base_scope=base_scope,
            app=app,
            path_parameters=path_parameters,
            mcp_context=mcp_context,
        )
        request_cls = resolve_handler_request_class(handler)
        dispatch_request: Request[Any, Any, Any] = request_cls(
            cast("Any", dispatch_scope),
            receive=cast("Any", receive),
        )
        response = await _run_handler_pipeline(
            handler,
            app,
            path_parameters,
            dispatch_request,
            stack,
        )

    if response.status_code >= _ERROR_STATUS_FLOOR:
        raise MCPToolErrorResult(response.content, status_code=response.status_code)
    return response


execute_handler = execute_tool


def blank_http_scope(app: "Litestar") -> "dict[str, Any]":
    """Return a minimum ASGI HTTP scope for stdio-mode dispatch.

    Keys mirror `litestar.testing.RequestFactory._create_scope` so
    Litestar's native dispatch pipeline finds everything it expects.
    Parity audited 2026-04-19 — the only delta is ``asgi.spec_version``:
    RequestFactory uses ``"3.0"`` (stale), we use the current ASGI spec
    version ``"2.4"``. Every other key matches what RequestFactory emits
    (after ``_build_dispatch_scope`` adds the per-request ``method``,
    ``path``, ``raw_path``, ``query_string``, ``headers``, ``path_params``,
    ``route_handler``, and ``path_template`` values).
    """
    return {
        "type": "http",
        "app": app,
        "litestar_app": app,
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "http",
        "root_path": "",
        "server": ("mcp-stdio", 0),
        "client": ("mcp-stdio", 0),
        "state": {},
        "session": {},
        "user": None,
        "auth": None,
        "extensions": {},
    }


def _apply_builtin_type_encoders(value: "Any", type_encoders: "TypeEncodersMap") -> "Any":
    """Apply `type_encoders` recursively to container items whose built-in types bypass msgspec `enc_hook`."""
    if value is None or isinstance(value, (str, bytes, bytearray)):
        for base in type(value).__mro__[:-1]:
            encoder = type_encoders.get(base)
            if encoder is not None and encoder is not base:
                return encoder(value)
        return value
    if isinstance(value, dict):
        return {k: _apply_builtin_type_encoders(v, type_encoders) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_apply_builtin_type_encoders(item, type_encoders) for item in value]
    return value


def _encode_json_value(
    value: "Any",
    *,
    serializer: "Callable[[Any], Any] | None",
    type_encoders: "TypeEncodersMap | None" = None,
) -> "Any":
    """Encode a Python value to JSON-compatible primitives using `type_encoders` and `serializer`."""
    if type_encoders:
        value = _apply_builtin_type_encoders(value, type_encoders)
    return decode_json(encode_json(value, serializer=serializer))


def _encode_content_value(
    item: "Any",
    *,
    serializer: "Callable[[Any], Any] | None",
    type_encoders: "TypeEncodersMap | None" = None,
) -> "Any":
    """Normalize `MCPToolResult.content` entries while leaving MCP helper blocks intact."""
    if isinstance(item, (MCPBlobResource, MCPResourceLink)):
        return item
    if is_content_block(item) or isinstance(item, str):
        return item
    if isinstance(item, (list, tuple)):
        return [_encode_content_value(entry, serializer=serializer, type_encoders=type_encoders) for entry in item]
    return _encode_json_value(item, serializer=serializer, type_encoders=type_encoders)


def _serialize_tool_result(tool_result: "MCPToolResult", handler: "HTTPRouteHandler") -> "MCPToolResult":
    """Apply route `type_encoders` and `msgspec` rules to an explicit `MCPToolResult`."""
    resolved = resolve_handler_type_encoders(handler)
    type_encoders: TypeEncodersMap | None = resolved or None
    serializer = get_serializer(type_encoders) if type_encoders else None
    normalized_content = _encode_content_value(
        tool_result.content,
        serializer=serializer,
        type_encoders=type_encoders,
    )
    encoded_structured = (
        _STRUCTURED_CONTENT_UNSET
        if tool_result.structured_content is _STRUCTURED_CONTENT_UNSET
        else _encode_json_value(
            tool_result.structured_content,
            serializer=serializer,
            type_encoders=type_encoders,
        )
    )
    return replace(tool_result, content=normalized_content, structured_content=encoded_structured)


async def _run_handler_pipeline(
    handler: "BaseRouteHandler",
    app: "Litestar",
    path_parameters: "dict[str, Any]",
    dispatch_request: "Request[Any, Any, Any]",
    stack: "AsyncExitStack",
) -> "MCPHandlerResponse":
    """Run guards, hooks, dependency resolution, handler dispatch, and response rendering."""
    try:
        try:
            if not HAS_OWNERSHIP_LAYERS and getattr(handler, "_injection_setup", None) is None:
                prepared = prepare_dynamic_handlers(handler, app)
                if prepared:
                    handler = prepared[0][0]

            state_scope = dispatch_request.scope.setdefault("state", {})
            app_dishka = getattr(app.state, "dishka_container", None)
            if "dishka_container" not in state_scope and callable(app_dishka):
                req_container = await stack.enter_async_context(
                    cast("Any", app_dishka)({Request: dispatch_request, ASGIConnection: dispatch_request})
                )
                state_scope["dishka_container"] = req_container

            raw_result = await invoke_route_handler(
                handler,
                app,
                path_parameters,
                dispatch_request,
                stack,
                enforce_guards=_enforce_guards,
                run_before_request=_run_before_request,
            )

            if isinstance(raw_result, MCPToolResult):
                raw_result = _serialize_tool_result(raw_result, cast("HTTPRouteHandler", handler))
                return MCPHandlerResponse(
                    content=raw_result,
                    status_code=200,
                    body=b"",
                    media_type="application/json",
                )

            if isinstance(raw_result, (MCPBlobResource, MCPInputRequiredResult, MCPResourceLink)) or (
                isinstance(raw_result, (list, tuple))
                and any(
                    isinstance(item, (MCPBlobResource, MCPInputRequiredResult, MCPResourceLink)) for item in raw_result
                )
            ):
                return MCPHandlerResponse(
                    content=raw_result,
                    status_code=200,
                    body=b"",
                    media_type="application/json",
                )

            http_handler = cast("HTTPRouteHandler", handler)
            asgi_app = await handler_to_response(http_handler, app, raw_result, dispatch_request)
            response = await _capture_asgi_response(
                asgi_app,
                dispatch_request,
                explicit_response_media_type=isinstance(raw_result, Response) and raw_result.media_type is not None,
            )
        except JSONRPCErrorException:
            raise
        except Exception as exc:
            await _run_after_exception_hooks(app, dispatch_request, exc)
            handled = await _dispatch_via_exception_handlers(handler, dispatch_request, exc)
            if handled is None:
                raise
            response = handled
    finally:
        await _run_after_response(handler, dispatch_request)
    return response


async def _enforce_guards(handler: "BaseRouteHandler", request: "Request[Any, Any, Any]") -> "None":
    """Run each guard resolved from ``handler.ownership_layers`` against ``request``.

    Walks app → router → controller → handler guards, same as Litestar's own
    HTTP dispatch. First failure aborts the invocation.
    """
    for guard in resolve_handler_guards(handler):
        result = guard(request, handler)
        if inspect.isawaitable(result):
            await result


def _hook_is_app_level(hook: "Any", app: "Litestar", attr: "str") -> "bool":
    """True when ``hook`` is the app-level hook already fired on the outer ``/mcp`` request.

    Litestar runs ``before_request`` / ``after_response`` as part of the
    handler's response pipeline, not via middleware — so the hook fires
    exactly once per HTTP request. Since each ``tools/call`` IS an HTTP
    request to ``/mcp``, the app-level hook already runs there. Firing it
    again for the synthesized tool dispatch would double-invoke. Hooks
    declared at route / controller / router scope live BELOW the ``/mcp``
    endpoint and don't fire on the outer request, so they must run here.
    """
    app_hook = getattr(app, attr, None)
    return app_hook is not None and hook is app_hook


async def _run_before_request(
    handler: "BaseRouteHandler",
    request: "Request[Any, Any, Any]",
) -> "Any":
    """Invoke the closest-wins ``before_request`` hook.

    Returns:
        `Empty` when no hook is declared or the resolved hook is the
        app-level hook (which already fired on the outer ``/mcp`` request);
        otherwise the hook's return value (truthy short-circuits the
        handler, falsy falls through to normal dispatch).
    """
    http_handler = cast("HTTPRouteHandler", handler)
    hook = resolve_handler_before_request(http_handler)
    if hook is None:
        return Empty
    if _hook_is_app_level(hook, request.app, "before_request"):
        return Empty
    raw: Any = hook(request)
    if inspect.isawaitable(raw):
        raw = await raw
    return raw


async def _run_after_response(
    handler: "BaseRouteHandler",
    request: "Request[Any, Any, Any]",
) -> "None":
    """Fire the closest-wins ``after_response`` hook; log and swallow failures.

    Skipped when the resolved hook is the app-level hook — the outer
    ``/mcp`` HTTP request already fires it.
    """
    http_handler = cast("HTTPRouteHandler", handler)
    hook = resolve_handler_after_response(http_handler)
    if hook is None:
        return
    if _hook_is_app_level(hook, request.app, "after_response"):
        return
    try:
        result = hook(request)
        if inspect.isawaitable(result):
            await result
    except Exception:
        _logger.exception("after_response hook failed during MCP tool dispatch")


async def _run_after_exception_hooks(
    app: "Litestar",
    request: "Request[Any, Any, Any]",
    exc: "Exception",
) -> "None":
    """Fire app-level ``after_exception`` observers; log and swallow each failure.

    Parity with Litestar HTTP: observers fire BEFORE ``exception_handlers``
    dispatch, so recovery still happens even when an observer throws.
    """
    observers = getattr(app, "after_exception", None) or []
    for observer in observers:
        try:
            result = observer(exc, request.scope)
            if inspect.isawaitable(result):
                await result
        except Exception:
            _logger.exception("after_exception hook failed during MCP tool dispatch")


async def _run_before_tool_call(
    config: "MCPConfig | None",
    tool_name: "str | None",
    arguments: "dict[str, Any]",
    request: "Request[Any, Any, Any]",
) -> "None":
    """Invoke ``MCPConfig.before_tool_call`` and swallow callback failures."""
    if config is None or tool_name is None or config.before_tool_call is None:
        return
    try:
        result = config.before_tool_call(tool_name, dict(arguments), request)
        if inspect.isawaitable(result):
            await result
    except Exception:
        _logger.exception("before_tool_call callback failed during MCP tool dispatch")


async def _run_after_tool_call(
    config: "MCPConfig | None",
    tool_name: "str | None",
    arguments: "dict[str, Any]",
    request: "Request[Any, Any, Any]",
    *,
    result: "Any",
    exception: "Exception | None",
    duration: "float",
) -> "None":
    """Invoke ``MCPConfig.after_tool_call`` and swallow callback failures."""
    if config is None or tool_name is None or config.after_tool_call is None:
        return
    try:
        hook_result = config.after_tool_call(
            tool_name,
            dict(arguments),
            request,
            result=result,
            exception=exception,
            duration=duration,
        )
        if inspect.isawaitable(hook_result):
            await hook_result
    except Exception:
        _logger.exception("after_tool_call callback failed during MCP tool dispatch")


async def _capture_asgi_response(
    asgi_app: "Any",
    request: "Request[Any, Any, Any]",
    *,
    explicit_response_media_type: "bool" = False,
) -> "MCPHandlerResponse":
    """Drive an ASGIApp against a sink-send, returning (content, status_code).

    ``handler.to_response`` returns an `ASGIResponse`. We invoke it
    with the dispatch request's scope/receive and a send callable that
    captures the ``http.response.start`` / ``http.response.body`` messages.
    The body is decoded as JSON; if the handler returned a non-JSON media
    type we surface a generic ``{"error": ..., "media_type": ...}`` payload
    with ``status_code=500`` so JSON-RPC callers see a well-formed error.
    """
    status_code = 0
    media_type = ""
    body_chunks: list[bytes] = []

    async def _sink_send(message: "Message") -> "None":
        nonlocal status_code, media_type
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            status_code = cast("int", message.get("status", 0))
            headers = cast("Sequence[tuple[bytes, bytes]]", message.get("headers", ()) or ())
            for key, value in headers:
                if key.lower() == b"content-type":
                    media_type = _normalize_content_type(value.decode("latin-1"))
                    break
        elif msg_type == "http.response.body":
            body = cast("bytes", message.get("body", b"") or b"")
            body_chunks.append(bytes(body))

    scope = cast("Scope", request.scope)
    receive: Receive = request.receive
    before_send_hooks = request.app.before_send
    if before_send_hooks:

        async def _wrapped_send(message: "Message") -> "None":
            for hook in before_send_hooks:
                await hook(message, scope)
            await _sink_send(message)

        send: Send = _wrapped_send
    else:
        send = _sink_send
    await asgi_app(scope, receive, send)

    if status_code == 0:
        return MCPHandlerResponse(
            content={"error": "MCP handler exited without sending an ASGI response"},
            status_code=_NON_JSON_STATUS,
            body=b"",
            media_type=media_type,
            explicit_response_media_type=explicit_response_media_type,
        )

    body = b"".join(body_chunks)
    if not body:
        return MCPHandlerResponse(
            content=None,
            status_code=status_code,
            body=b"",
            media_type=media_type,
            explicit_response_media_type=explicit_response_media_type,
        )

    if _is_json_media_type(media_type):
        try:
            content = decode_json(body)
        except SerializationException:
            return MCPHandlerResponse(
                content={"error": "invalid JSON response from MCP handler", "media_type": media_type or "unknown"},
                status_code=_NON_JSON_STATUS,
                body=body,
                media_type=media_type,
                explicit_response_media_type=explicit_response_media_type,
            )
        return MCPHandlerResponse(
            content=content,
            status_code=status_code,
            body=body,
            media_type=media_type,
            explicit_response_media_type=explicit_response_media_type,
        )

    if _is_text_media_type(media_type):
        try:
            content = body.decode("utf-8")
        except UnicodeDecodeError:
            content = body
        return MCPHandlerResponse(
            content=content,
            status_code=status_code,
            body=body,
            media_type=media_type,
            explicit_response_media_type=explicit_response_media_type,
        )

    return MCPHandlerResponse(
        content=body,
        status_code=status_code,
        body=body,
        media_type=media_type,
        explicit_response_media_type=explicit_response_media_type,
    )


def _normalize_content_type(raw_value: "str") -> "str":
    """Normalize an HTTP ``content-type`` header value while preserving non-charset parameters."""
    parts = raw_value.split(";")
    base = parts[0].strip()
    if not base:
        return ""
    kept_params: list[str] = []
    for raw_param in parts[1:]:
        stripped = raw_param.strip()
        if not stripped:
            continue
        param_name = stripped.split("=", 1)[0].strip().lower()
        if param_name == "charset":
            continue
        kept_params.append(raw_param.rstrip())
    return ";".join([base, *kept_params])


def _is_json_media_type(media_type: "str") -> "bool":
    """Return whether ``media_type`` is JSON-compatible."""
    base = media_type.split(";", 1)[0].strip().lower()
    return base == "application/json" or base.endswith("+json")


def _is_text_media_type(media_type: "str") -> "bool":
    """Return whether ``media_type`` can be safely exposed as MCP text."""
    base = media_type.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in _TEXT_MEDIA_TYPES or base.endswith(("+json", "+xml"))


async def _dispatch_via_exception_handlers(
    handler: "BaseRouteHandler",
    request: "Request[Any, Any, Any]",
    exc: "Exception",
) -> "MCPHandlerResponse | None":
    """Look up an exception handler matching Litestar's status-code then MRO precedence.

    Returns:
        Captured response when a handler matches and renders a response;
        ``None`` when no handler matches (caller must re-raise).
    """
    exception_handlers = resolve_handler_exception_handlers(handler) or {}
    matched = None
    default_handler = None
    if isinstance(exc, HTTPException):
        matched = exception_handlers.get(exc.status_code)
    else:
        default_handler = exception_handlers.get(500)
    if matched is None:
        for exc_type in type(exc).__mro__:
            candidate = exception_handlers.get(exc_type)
            if candidate is not None:
                matched = candidate
                break
    if matched is None:
        matched = default_handler
    if matched is None:
        return None

    raw: Any = matched(request, exc)
    if inspect.isawaitable(raw):
        raw = await raw

    if isinstance(raw, Response):
        status = int(getattr(raw, "status_code", 200))
        raw_media_type = getattr(raw, "media_type", None)
        unwrapped_media_type = getattr(raw_media_type, "value", raw_media_type)
        media_type = str(unwrapped_media_type or "application/json")
        if isinstance(raw.content, bytes):
            body = raw.content
        elif isinstance(raw.content, str) and not _is_json_media_type(media_type):
            body = raw.content.encode("utf-8")
        else:
            body = encode_json(raw.content)
        return MCPHandlerResponse(content=raw.content, status_code=status, body=body, media_type=media_type)

    return MCPHandlerResponse(content=raw, status_code=500, body=encode_json(raw), media_type="application/json")


_PATH_PARAMETERS_CACHE_STATE_KEY = "_litestar_mcp_path_parameters_cache"


def register_route_path_parameters(
    app: "Litestar",
    handler: "BaseRouteHandler",
    path_parameters: "Mapping[str, Any]",
) -> "None":
    """Cache path parameter definitions for a detached dynamic handler on ``app.state``."""
    cache: dict[Any, dict[str, Any]] | None = getattr(app.state, _PATH_PARAMETERS_CACHE_STATE_KEY, None)
    if cache is None:
        cache = {}
        setattr(app.state, _PATH_PARAMETERS_CACHE_STATE_KEY, cache)
    cache[handler] = dict(path_parameters)


def _find_route_path_parameters(app: "Litestar", handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Look up ``path_parameters`` for the route owning ``handler``.

    Memoized on ``app.state`` and strongly keyed by handler so slotted route
    handlers that do not support weak references remain usable. App lifetime
    bounds retention and prevents one app's route tree from contaminating
    another app's lookup results.
    """
    cache: dict[Any, dict[str, Any]] | None = getattr(app.state, _PATH_PARAMETERS_CACHE_STATE_KEY, None)
    if cache is None:
        cache = {}
        setattr(app.state, _PATH_PARAMETERS_CACHE_STATE_KEY, cache)
    cached = cache.get(handler)
    if cached is not None:
        return dict(cached)
    for route in app.routes:
        for candidate in getattr(route, "route_handlers", []):
            if candidate is handler:
                found = dict(getattr(route, "path_parameters", {}))
                cache[handler] = found
                return dict(found)
        candidate = getattr(route, "route_handler", None)
        if candidate is handler:
            found = dict(getattr(route, "path_parameters", {}))
            cache[handler] = found
            return dict(found)
    return {}


def _coerce_path_params(
    path_parameters: "dict[str, PathParameterDefinition]",
    raw_values: "dict[str, Any]",
) -> "dict[str, Any]":
    """Coerce raw path-param strings to their declared types via Litestar.

    Uses `litestar._asgi.routing_trie.traversal.parse_path_params`, the
    same ``@lru_cache(1024)``-memoized helper Litestar's ASGI router runs on
    every inbound request. Covers every built-in parser (``uuid``, ``int``,
    ``float``, ``decimal``, ``date``, ``datetime``, ``time``, ``timedelta``,
    ``path``) plus custom parsers registered on the app.

    Args:
        path_parameters: The owning route's ``path_parameters`` dict — each
            value is a `litestar.types.internal_types.PathParameterDefinition`
            carrying the parser callable (``None`` for plain ``str``).
        raw_values: Subset of ``tool_args`` that matched path-parameter names.

    Returns:
        A new dict with each value parsed to its declared type. Values for
        which the route declares no parser (e.g. ``{name:str}``) pass through
        unchanged because ``PathParameterDefinition.parser`` is ``None``.

    Raises:
        MCPPathParamCoercionError: When a value cannot be parsed.
    """
    if not path_parameters or not raw_values:
        return dict(raw_values)
    present = tuple(defn for name, defn in path_parameters.items() if name in raw_values)
    if not present:
        return {}
    parsed: dict[str, Any] = {}
    for defn in present:
        raw_val = raw_values[defn.name]
        if defn.parser is None:
            parsed[defn.name] = str(raw_val)
            continue
        try:
            parsed[defn.name] = defn.parser(str(raw_val))
        except (ValueError, TypeError) as exc:
            raise MCPPathParamCoercionError(defn.name, raw_val, exc) from exc
    return parsed


def _substitute_path(template: "str", path_params: "dict[str, Any]") -> "str":
    """Replace ``{name}`` / ``{name:type}`` placeholders in ``template`` in a single pass.

    Matches exact parameter names (with optional ``:type`` suffix) through a
    callback so replacement values containing backslashes or ``{other}``
    placeholders are inserted verbatim without re-interpretation.
    """
    if not path_params:
        return template

    def _replace(match: "re.Match[str]") -> "str":
        name = match.group(1)
        return str(path_params[name]) if name in path_params else match.group(0)

    return _PATH_PLACEHOLDER_RE.sub(_replace, template)


def _split_tool_args(
    handler: "BaseRouteHandler",
    tool_args: "dict[str, Any]",
    path_parameters: "dict[str, Any]",
) -> "tuple[dict[str, Any], dict[str, Any], bytes]":
    """Partition ``tool_args`` into (path_params, query_params, body_bytes).

    Wire-name aliases (``Parameter(name=...)``) are kept verbatim in
    ``query_payload`` so Litestar's signature-model extractor can resolve
    them against the declared parameter name. To decide whether a key
    represents a scalar handler kwarg, the alias map is consulted: a
    wire-name key counts as a scalar parameter when its aliased python name
    appears in the advertised parameter list.

    For compatibility, an aliased parameter also accepts its python name and
    is rewritten to the wire name before dispatch. Clients written against a
    schema that advertised the python name therefore keep working instead of
    silently losing the argument. The wire name wins when both are supplied.
    """
    advertised_params = get_advertised_handler_parameters(handler, path_parameters=path_parameters)
    typed_parameters = get_typed_tool_parameters(handler)
    resolved_args, consumed, legacy_python_aliases = resolve_tool_argument_aliases(
        tool_args, advertised_params, typed_tool=typed_parameters is not None
    )

    path_values = {k: tool_args[k] for k in path_parameters if k in tool_args}
    consumed.update(path_values)

    for key, wire_name in legacy_python_aliases.items():
        _logger.warning(
            "Tool argument %r is the python name of parameter advertised as %r; "
            "accepting it for compatibility. Send %r instead.",
            key,
            wire_name,
            wire_name,
        )
    if typed_parameters is not None:
        remaining_typed = {k: v for k, v in tool_args.items() if k not in consumed}
        typed_body = {
            **remaining_typed,
            **{
                param.python_name: resolved_args[param.wire_name]
                for param in typed_parameters
                if param.wire_name in resolved_args
            },
        }
        provider_query = {
            param.wire_name: resolved_args[param.wire_name]
            for param in advertised_params[len(typed_parameters) :]
            if param.wire_name in resolved_args
        }
        return path_values, provider_query, encode_json(typed_body, serializer=handler.default_serializer)

    query_payload: dict[str, Any] = {}
    for wire_name, value in resolved_args.items():
        if wire_name in path_parameters and wire_name not in path_values:
            path_values[wire_name] = value
        elif wire_name not in path_parameters:
            query_payload[wire_name] = value

    remaining = {k: v for k, v in tool_args.items() if k not in consumed}

    body_payload: Any = None
    body_supplied = False
    raw_tool_args = bool((getattr(handler, "opt", None) or {}).get("_mcp_raw_tool_args"))
    body_field = get_handler_body_field(handler)
    body_param_name = getattr(body_field, "name", None) if body_field is not None else None
    if body_param_name is not None:
        if body_param_name in remaining:
            body_payload = remaining[body_param_name]
            body_supplied = True
        else:
            body_payload = remaining
            body_supplied = bool(body_payload)
    elif raw_tool_args and remaining:
        body_payload = dict(remaining)
        body_supplied = True

    body = encode_json(body_payload, serializer=handler.default_serializer) if body_supplied else b""
    return path_values, query_payload, body


def _build_dispatch_scope(
    handler: "BaseRouteHandler",
    tool_args: "dict[str, Any]",
    *,
    base_scope: "dict[str, Any] | None",
    app: "Litestar",
    path_parameters: "dict[str, Any]",
    mcp_context: "Any | None" = None,
) -> "tuple[dict[str, Any], Callable[[], Awaitable[dict[str, Any]]]]":
    """Shape ``tool_args`` into an ASGI scope + receive for ``handler``.

    HTTP mode (``base_scope`` from the inbound /mcp request) inherits
    middleware-populated state (``scope["state"]`` — e.g., Dishka's request
    container, authentication user) so request-scoped DI flows through.
    Without a base scope, CLI and direct invocations start from a blank scope.
    """
    path_values, query_values, body = _split_tool_args(handler, tool_args, path_parameters)
    coerced_path_values = _coerce_path_params(path_parameters, path_values)
    path_template = next(iter(handler.paths)) if handler.paths else "/"
    path = _substitute_path(path_template, coerced_path_values)
    filtered_query = {key: value for key, value in query_values.items() if value is not None}
    query_string = urlencode(filtered_query, doseq=True).encode("ascii") if filtered_query else b""

    scope = blank_http_scope(app)
    if base_scope is not None:
        raw_state = base_scope.get("state")
        inherited_state = State(raw_state).dict() if isinstance(raw_state, Mapping) else {}
        for transient_key in _TRANSIENT_INHERITED_STATE_KEYS:
            inherited_state.pop(transient_key, None)
        scope["state"] = inherited_state
        for passthrough in ("user", "auth", "session", "litestar_security"):
            if passthrough in base_scope:
                scope[passthrough] = base_scope[passthrough]

    scope_state = scope.setdefault("state", {})
    scope_state[_INTERNAL_DISPATCH_SCOPE_KEY] = True
    if mcp_context is not None:
        scope_state[MCP_REQUEST_CONTEXT_STATE_KEY] = mcp_context

    http_methods = getattr(handler, "http_methods", None) or ("POST",)
    method = next(iter(http_methods))
    headers: list[tuple[bytes, bytes]] = []
    if base_scope is not None:
        headers.extend(
            (key, value)
            for key, value in base_scope.get("headers", ())
            if key.lower() not in _EXCLUDED_DISPATCH_HEADERS
        )
    if body:
        headers.append((b"content-type", b"application/json"))

    scope.update(
        {
            "method": method,
            "path": path,
            "raw_path": quote(path, safe="/:@!$&'()*+,;=").encode("ascii"),
            "query_string": query_string,
            "headers": headers,
            "path_params": coerced_path_values,
            "route_handler": handler,
            "path_template": path_template,
        },
    )

    async def receive() -> "dict[str, Any]":
        return {"type": "http.request", "body": body, "more_body": False}

    return scope, receive

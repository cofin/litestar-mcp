# ruff: noqa: N818
"""JSON-RPC 2.0 message routing for MCP."""

import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "DispatchNext",
    "JSONRPCError",
    "JSONRPCErrorException",
    "JSONRPCMiddleware",
    "JSONRPCRequest",
    "JSONRPCRouter",
    "MethodHandler",
    "error_response",
    "parse_request",
)

_logger = logging.getLogger(__name__)
_MAX_METHOD_REFLECTION_LEN = 128

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass
class JSONRPCError:
    """A JSON-RPC 2.0 error object."""

    code: "int"
    """Integer error code."""
    message: "str"
    """Short description of the error."""
    data: "Any | None" = None
    """Optional additional error data."""

    def to_dict(self) -> "dict[str, Any]":
        """Convert to a JSON-serializable dict."""
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            d["data"] = self.data
        return d


@dataclass
class JSONRPCRequest:
    """A parsed JSON-RPC 2.0 request."""

    jsonrpc: "str"
    """JSON-RPC protocol version (`"2.0"`)."""
    method: "str"
    """The RPC method name."""
    id: "Any | None" = None
    """Request identifier (absent for notifications)."""
    params: "dict[str, Any]" = field(default_factory=dict)
    """Method parameters."""
    has_id: "bool | None" = field(default=None, repr=False, compare=False)
    """Explicit key presence flag set by ``parse_request`` to distinguish omitted vs null ``id``."""

    @property
    def is_notification(self) -> "bool":
        """Whether this is a notification (no id field)."""
        if self.has_id is not None:
            return not self.has_id
        return self.id is None


MethodHandler = Callable[[dict[str, Any], "MCPRequestContext"], Coroutine[Any, Any, dict[str, Any]]]
DispatchNext = Callable[["JSONRPCRequest", "MCPRequestContext"], Awaitable["dict[str, Any] | None"]]


@runtime_checkable
class JSONRPCMiddleware(Protocol):
    """Async middleware wrapping `JSONRPCRouter.dispatch`."""

    async def __call__(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Intercept a JSON-RPC request and delegate to `call_next`."""
        ...


def _wrap_middleware(middleware: "JSONRPCMiddleware", call_next: "DispatchNext") -> "DispatchNext":
    async def _step(request: "JSONRPCRequest", context: "MCPRequestContext") -> "dict[str, Any] | None":
        return await middleware(request, context, call_next)

    return _step


class JSONRPCRouter:
    """Dispatches JSON-RPC 2.0 requests to registered method handlers.

    Handlers are async callables that accept a params dict and return a result dict.
    """

    def __init__(self, *, middleware: "Sequence[JSONRPCMiddleware]" = ()) -> "None":
        self._methods: dict[str, MethodHandler] = {}
        self._middleware: list[JSONRPCMiddleware] = list(middleware)

    @property
    def methods(self) -> "dict[str, MethodHandler]":
        """Get registered methods."""
        return self._methods

    @property
    def middleware(self) -> "tuple[JSONRPCMiddleware, ...]":
        """Return registered JSON-RPC middleware in outer-to-inner execution order."""
        return tuple(self._middleware)

    def add_middleware(self, middleware: "JSONRPCMiddleware") -> "None":
        """Append a middleware callable to the end of the dispatch pipeline."""
        self._middleware.append(middleware)

    def register(self, method: "str", handler: "MethodHandler") -> "None":
        """Register a handler for a JSON-RPC method.

        Args:
            method: The method name (e.g., "tools/list").
            handler: Async callable(params) -> result dict.
        """
        self._methods[method] = handler

    async def dispatch(
        self, request: "JSONRPCRequest", request_context: "MCPRequestContext"
    ) -> "dict[str, Any] | None":
        """Dispatch a JSON-RPC request through the middleware pipeline to the handler.

        Any uncaught handler or middleware exception becomes ``INTERNAL_ERROR``; the
        message stays in the server log while the wire payload carries only the
        exception type so connection strings, paths, or other internal details
        are never disclosed.

        Args:
            request: The parsed JSON-RPC request.
            request_context: Context of the current request.

        Returns:
            A JSON-RPC response dict, or None for notifications.
        """

        async def _invoke_method(req: "JSONRPCRequest", ctx: "MCPRequestContext") -> "dict[str, Any] | None":
            handler = self._methods.get(req.method)
            if handler is None:
                if req.is_notification:
                    return None
                reflected_method = req.method[:_MAX_METHOD_REFLECTION_LEN]
                raise JSONRPCErrorException(
                    JSONRPCError(code=METHOD_NOT_FOUND, message=f"Method not found: {reflected_method}")
                )
            result = await handler(req.params, ctx)
            if req.is_notification:
                return None
            return _success_response(req.id, result)

        chain: DispatchNext = _invoke_method
        for middleware in reversed(self._middleware):
            chain = _wrap_middleware(middleware, chain)

        try:
            return await chain(request, request_context)
        except JSONRPCErrorException as exc:
            if request.is_notification:
                return None
            return _error_response(request.id, exc.error)
        except Exception as exc:
            _logger.exception("JSON-RPC handler %r raised", request.method)
            if request.is_notification:
                return None
            return _error_response(
                request.id,
                JSONRPCError(
                    code=INTERNAL_ERROR,
                    message="Internal error",
                    data={"error": type(exc).__name__},
                ),
            )


class JSONRPCErrorException(Exception):
    """Raised by method handlers to signal a JSON-RPC error."""

    def __init__(self, error: "JSONRPCError") -> "None":
        self.error = error
        super().__init__(error.message)


def parse_request(raw: "Any") -> "JSONRPCRequest":
    """Parse and validate a raw JSON body into a JSONRPCRequest.

    Args:
        raw: The deserialized JSON body.

    Returns:
        A validated JSONRPCRequest.

    Raises:
        JSONRPCErrorException: If the request is malformed.
    """
    if not isinstance(raw, dict):
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_REQUEST, message="Request must be a JSON object"))

    if raw.get("jsonrpc") != "2.0":
        raise JSONRPCErrorException(
            JSONRPCError(code=INVALID_REQUEST, message="Missing or invalid 'jsonrpc' field; must be '2.0'")
        )

    method = raw.get("method")
    if not isinstance(method, str):
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_REQUEST, message="Missing or invalid 'method' field"))

    raw_params = raw.get("params")
    if "params" in raw and not isinstance(raw_params, dict):
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Request 'params' must be a JSON object"))

    return JSONRPCRequest(
        jsonrpc="2.0",
        method=method,
        id=raw.get("id"),
        params=raw_params if isinstance(raw_params, dict) else {},
        has_id="id" in raw,
    )


def error_response(msg_id: "Any", error: "JSONRPCError") -> "dict[str, Any]":
    """Build a JSON-RPC error response (public API).

    Args:
        msg_id: The request id (may be None for parse errors).
        error: The error object.

    Returns:
        A JSON-RPC error response dict.
    """
    return _error_response(msg_id, error)


def _success_response(msg_id: "Any", result: "dict[str, Any]") -> "dict[str, Any]":
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error_response(msg_id: "Any", error: "JSONRPCError") -> "dict[str, Any]":
    return {"jsonrpc": "2.0", "id": msg_id, "error": error.to_dict()}

# ruff: noqa: N818, PLR0911
"""JSON-RPC 2.0 message routing for MCP."""

import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.mcp.service import MCPRequestContext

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


class JSONRPCRouter:
    """Dispatches JSON-RPC 2.0 requests to registered method handlers.

    Handlers are async callables that accept a params dict and return a result dict.
    """

    def __init__(self) -> "None":
        self._methods: dict[str, MethodHandler] = {}

    @property
    def methods(self) -> "dict[str, MethodHandler]":
        """Get registered methods."""
        return self._methods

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
        """Dispatch a JSON-RPC request to the appropriate handler.

        Any uncaught handler exception becomes ``INTERNAL_ERROR``; the message
        stays in the server log while the wire payload carries only the
        exception type so connection strings, paths, or other internal details
        are never disclosed.

        Args:
            request: The parsed JSON-RPC request.
            request_context: Context of the current request.

        Returns:
            A JSON-RPC response dict, or None for notifications.
        """
        handler = self._methods.get(request.method)
        if handler is None:
            if request.is_notification:
                return None
            reflected_method = request.method[:_MAX_METHOD_REFLECTION_LEN]
            return _error_response(
                request.id,
                JSONRPCError(code=METHOD_NOT_FOUND, message=f"Method not found: {reflected_method}"),
            )

        try:
            result = await handler(request.params, request_context)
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
        else:
            if request.is_notification:
                return None
            return _success_response(request.id, result)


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

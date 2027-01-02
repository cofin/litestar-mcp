"""Shared outbound MCP client transport protocol and cursor-pagination mixin."""

import asyncio
import contextlib
import math
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from litestar.exceptions import SerializationException

from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp._network import URLPolicyError
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Mapping
    from typing import NoReturn, Self

    import httpx

__all__ = ("BaseMCPClientTransport", "MCPClientTransport", "extract_tool_call_result")

_MAX_PAGINATION_PAGES = 1000


def _validate_positive_int(value: "Any", *, field_name: "str") -> "int":
    """Validate that `value` is a positive non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{field_name} must be a positive integer"
        raise ValueError(msg)
    return value


def _validate_positive_finite(value: "Any", *, field_name: "str") -> "float":
    """Validate that `value` is a positive finite non-boolean number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{field_name} must be a positive finite number"
        raise ValueError(msg)
    return float(value)


def _validate_no_control_breaks(value: "str", *, label: "str") -> "None":
    """Reject NUL bytes and CR/LF line breaks in `value`."""
    if "\x00" in value or "\r" in value or "\n" in value:
        msg = f"{label} must not contain NUL or CR/LF characters"
        raise ValueError(msg)


async def _run_async_notification(outcome: "Awaitable[None]", method: "Any", logger: "logging.Logger") -> "None":
    """Await an async notification handler while isolating user exceptions from the reader loop."""
    try:
        await outcome
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Async notification handler raised while processing %r", method)


def _build_jsonrpc_error(error_payload: "Any") -> "MCPClientError":
    """Convert a JSON-RPC 2.0 `error` object into `MCPClientError`."""
    if isinstance(error_payload, dict):
        raw_code = error_payload.get("code")
        code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
        return MCPClientError(str(error_payload.get("message", "MCP error")), code=code, data=error_payload.get("data"))
    return MCPClientError(str(error_payload))


def _raise_for_redirect(
    response: "httpx.Response",
    *,
    label: "str",
    error_cls: "type[Exception]" = URLPolicyError,
    context: "str | None" = None,
) -> "NoReturn":
    """Raise `error_cls` describing a refused HTTP 3xx redirect response."""
    location = response.headers.get("location", "")
    msg = f"{label} refused HTTP {response.status_code} redirect"
    if context:
        msg = f"{msg} while {context}"
    if location:
        msg = f"{msg} to {location!r}"
    raise error_cls(msg)


def _raise_for_sse_http_error(status_code: "int", raw_body: "bytes", *, message: "str") -> "NoReturn":
    """Raise `MCPClientError` for HTTP `>= 400` responses when opening an SSE stream."""
    err_body: Any = None
    if raw_body:
        with contextlib.suppress(SerializationException, ValueError, TypeError):
            err_body = decode_json(raw_body)
    if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
        err = _build_jsonrpc_error(err_body["error"])
        msg = f"HTTP {status_code}: {err}"
        raise MCPClientError(msg, code=err.code, data=err.data)
    msg = f"HTTP {status_code} {message}"
    raise MCPClientError(msg)


@runtime_checkable
class MCPClientTransport(Protocol):
    """Unified async protocol implemented by all outbound MCP client transports."""

    protocol_version: str
    """Active MCP wire protocol version."""
    server_capabilities: dict[str, Any]
    """Capabilities reported by the remote server during handshake."""
    server_info: dict[str, Any]
    """Implementation metadata reported by the remote server."""

    @property
    def tools(self) -> "list[dict[str, Any]]":
        """Return cached list of discovered tools."""
        ...

    async def __aenter__(self) -> "Self":
        """Enter async transport context."""
        ...

    async def __aexit__(self, *exc: "object") -> "None":
        """Exit async transport context and release underlying resources."""
        ...

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Perform protocol discovery or initialization handshake with the remote server."""
        ...

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send a JSON-RPC 2.0 request and return the result payload."""
        ...

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Send a JSON-RPC 2.0 notification without a request identifier."""
        ...

    async def list_tools(self) -> "list[dict[str, Any]]":
        """List all remote tools across all pagination cursors."""
        ...

    async def call_tool(self, name: "str", arguments: "Mapping[str, Any] | None" = None) -> "Any":
        """Invoke a remote tool by name and return its extracted result."""
        ...

    async def list_resources(self) -> "list[dict[str, Any]]":
        """List all static remote resources across all pagination cursors."""
        ...

    async def list_resource_templates(self) -> "list[dict[str, Any]]":
        """List all remote RFC 6570 resource URI templates across all pagination cursors."""
        ...

    async def read_resource(self, uri: "str") -> "dict[str, Any]":
        """Read a remote resource by concrete URI."""
        ...

    async def list_prompts(self) -> "list[dict[str, Any]]":
        """List all remote prompts across all pagination cursors."""
        ...

    async def get_prompt(self, name: "str", arguments: "Mapping[str, str] | None" = None) -> "dict[str, Any]":
        """Render a remote prompt by name with optional string arguments."""
        ...

    async def close(self) -> "None":
        """Close the transport and release any owned resources."""
        ...


def extract_tool_call_result(response: "dict[str, Any]") -> "Any":
    """Extract structured content, single text, or content blocks from a `tools/call` response.

    Matches `MCPStreamableHTTPClient.call_tool` semantics: raises `MCPClientError` with
    `data=response` when `isError` is truthy, returns `structuredContent` when present,
    unwraps a single text content block to `str`, or returns the `content` block list.

    Args:
        response: Raw JSON-RPC result dictionary returned by `tools/call`.

    Returns:
        Extracted structured payload, unwrapped single text string, content block list,
        or the original `response` mapping when neither `structuredContent` nor `content`
        is present.

    Raises:
        MCPClientError: When `response.get("isError")` is truthy.
    """
    if response.get("isError"):
        raw_content = response.get("content")
        content_items = raw_content if isinstance(raw_content, list) else []
        text_parts = [
            item["text"]
            for item in content_items
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        joined = "\n".join(text_parts)
        error_message = joined if text_parts and joined else "Tool execution failed"
        raise MCPClientError(error_message, data=response)

    if response.get("structuredContent") is not None:
        return response["structuredContent"]

    content = response.get("content")
    if isinstance(content, list):
        text_blocks = [item for item in content if isinstance(item, dict) and item.get("type") == "text"]
        if len(text_blocks) == 1 and len(content) == 1:
            return text_blocks[0].get("text", "")
        return content
    return response


class BaseMCPClientTransport:
    """Shared pagination and primitive helpers for concrete MCP client transports."""

    protocol_version: str
    """Active MCP wire protocol version."""
    server_capabilities: dict[str, Any]
    """Capabilities reported by the remote server during handshake."""
    server_info: dict[str, Any]
    """Implementation metadata reported by the remote server."""

    def __init__(self, *, protocol_version: "str" = MCP_PROTOCOL_VERSION) -> "None":
        """Initialize shared protocol metadata and cached tool list."""
        self.protocol_version = protocol_version
        self.server_capabilities = {}
        self.server_info = {}
        self._discovered_tools: list[dict[str, Any]] = []

    @property
    def tools(self) -> "list[dict[str, Any]]":
        """Return a shallow copy of the cached discovered tool descriptors."""
        return list(self._discovered_tools)

    async def __aenter__(self) -> "Self":
        """Enter async transport lifecycle context."""
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Exit async transport lifecycle context and close underlying resources."""
        await self.close()

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Perform protocol discovery or initialization handshake with the remote server."""
        raise NotImplementedError

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send a JSON-RPC 2.0 request and return the result payload."""
        raise NotImplementedError

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Send a JSON-RPC 2.0 notification without expecting a response."""
        raise NotImplementedError

    async def close(self) -> "None":
        """Close the transport and release any owned resources."""
        return None

    async def _paginate(
        self, method: "str", item_key: "str", base_params: "Mapping[str, Any] | None" = None
    ) -> "list[dict[str, Any]]":
        """Collect all pages for a cursor-paginated MCP method with cycle and page caps."""
        collected: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_PAGINATION_PAGES):
            params: dict[str, Any] = dict(base_params) if base_params is not None else {}
            if cursor is not None:
                params["cursor"] = cursor
            res = await self.request(method, params)
            items = res.get(item_key, [])
            if isinstance(items, list):
                collected.extend(item for item in items if isinstance(item, dict))
            next_cursor = res.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return collected

    async def list_tools(self) -> "list[dict[str, Any]]":
        """List all remote tools across all pagination cursors and update the cached `tools` list."""
        all_tools = await self._paginate("tools/list", "tools")
        self._discovered_tools = all_tools
        return list(all_tools)

    async def call_tool(self, name: "str", arguments: "Mapping[str, Any] | None" = None) -> "Any":
        """Invoke a remote tool by name and return its extracted result."""
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments or {})}
        response = await self.request("tools/call", params)
        return extract_tool_call_result(response)

    async def list_resources(self) -> "list[dict[str, Any]]":
        """List all static remote resources across all pagination cursors."""
        return await self._paginate("resources/list", "resources")

    async def list_resource_templates(self) -> "list[dict[str, Any]]":
        """List all remote RFC 6570 resource URI templates across all pagination cursors."""
        return await self._paginate("resources/templates/list", "resourceTemplates")

    async def read_resource(self, uri: "str") -> "dict[str, Any]":
        """Read a remote resource by concrete URI."""
        return await self.request("resources/read", {"uri": uri})

    async def list_prompts(self) -> "list[dict[str, Any]]":
        """List all remote prompts across all pagination cursors."""
        return await self._paginate("prompts/list", "prompts")

    async def get_prompt(self, name: "str", arguments: "Mapping[str, str] | None" = None) -> "dict[str, Any]":
        """Render a remote prompt by name with optional string arguments."""
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = dict(arguments)
        return await self.request("prompts/get", params)

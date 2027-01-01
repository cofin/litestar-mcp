"""Shared outbound HTTP header validation, hop-by-hop constants, and cookie-isolation hooks."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx

HTTP_REDIRECT_MIN = 300
HTTP_ERROR_MIN = 400
HOP_BY_HOP_HEADERS: frozenset[str] = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "upgrade",
    "cookie",
})
_FORBIDDEN_CHARS = ("\r", "\n", "\x00")


def validate_header_name(name: "Any") -> "str":
    """Validate an outbound HTTP header name against control chars, colons, and whitespace."""
    if not isinstance(name, str):
        msg = f"HTTP header name must be a string, got {type(name).__name__}"
        raise TypeError(msg)
    if (
        not name
        or name != name.strip()
        or ":" in name
        or any(ch.isspace() for ch in name)
        or any(ch in name for ch in _FORBIDDEN_CHARS)
    ):
        msg = f"Invalid outbound HTTP header name: {name!r}"
        raise ValueError(msg)
    return name


def validate_header_value(value: "Any", *, header_name: "str") -> "str":
    """Validate an outbound HTTP header value against CR, LF, and NUL control characters."""
    if not isinstance(value, str):
        msg = f"HTTP header {header_name!r} value must be a string, got {type(value).__name__}"
        raise TypeError(msg)
    if any(ch in value for ch in _FORBIDDEN_CHARS):
        msg = f"Outbound HTTP header {header_name!r} contains disallowed CR/LF or NUL control characters"
        raise ValueError(msg)
    return value


def validate_header_pair(header_name: "str", header_value: "str") -> "None":
    """Validate both an outbound HTTP header name and its value."""
    validated_name = validate_header_name(header_name)
    validate_header_value(header_value, header_name=validated_name)


def set_header_ci(resolved: "dict[str, str]", key_by_lower: "dict[str, str]", name: "str", value: "str") -> "None":
    """Insert or replace a header case-insensitively without leaving duplicate-case keys."""
    lower = name.strip().lower()
    previous = key_by_lower.get(lower)
    if previous is not None and previous != name:
        resolved.pop(previous, None)
    resolved[name] = value
    key_by_lower[lower] = name


async def strip_cookie_header(request: "httpx.Request") -> "None":
    """Remove any outbound `Cookie` header before transmitting a shared-client request."""
    if "cookie" in request.headers:
        del request.headers["cookie"]


def make_clear_cookies_hook(
    get_client: "Callable[[], httpx.AsyncClient | None]",
    *,
    after_clear: "Callable[[httpx.Response], Any] | None" = None,
) -> "Callable[[httpx.Response], Awaitable[None]]":
    """Return an `httpx` response hook that clears cookies and optionally calls `after_clear`."""

    async def _on_response(response: "httpx.Response") -> "None":
        client = get_client()
        if client is not None:
            client.cookies.clear()
        if after_clear is not None:
            after_clear(response)

    return _on_response

"""Dual ``httpx`` and optional ``httpx2`` runtime selection helpers."""

import importlib
import os
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx

from litestar_mcp.core.exceptions import MissingDependencyError

__all__ = (
    "ASYNC_CLIENT_TYPES",
    "CONNECT_ERRORS",
    "HTTP_ERRORS",
    "HTTP_MODULES",
    "NON_NETWORK_TRANSPORT_TYPES",
    "TRANSPORT_ERRORS",
    "AsyncByteStreamBase",
    "AsyncTransportBase",
    "AuthBase",
    "TransportErrorBase",
    "default_http_module",
    "http_module_for",
    "resolve_http_backend",
)

if TYPE_CHECKING:
    AuthBase = httpx.Auth
    AsyncTransportBase = httpx.AsyncBaseTransport
    AsyncByteStreamBase = httpx.AsyncByteStream
    TransportErrorBase = httpx.TransportError

HttpBackend = Literal["httpx", "httpx2"]

_VALID_HTTP_BACKENDS: frozenset[str] = frozenset({"httpx", "httpx2"})
_HTTP_BACKEND_ENV_VAR = "LITESTAR_MCP_HTTP_BACKEND"
_MODULE_TYPE_NAMES: tuple[str, ...] = ("AsyncClient", "AsyncBaseTransport", "Auth", "Request", "Timeout")


def _load_http_modules() -> tuple[Any, ...]:
    modules: list[Any] = [httpx]
    try:
        candidate = importlib.import_module("httpx2")
    except ModuleNotFoundError as exc:
        if exc.name != "httpx2":
            raise
    else:
        if all(loaded is not candidate for loaded in modules):
            modules.append(candidate)
    return tuple(modules)


HTTP_MODULES: tuple[Any, ...] = _load_http_modules()
HTTP_ERRORS: tuple[type[Exception], ...] = tuple(module.HTTPError for module in HTTP_MODULES)
TRANSPORT_ERRORS: tuple[type[Exception], ...] = tuple(module.TransportError for module in HTTP_MODULES)
CONNECT_ERRORS: tuple[type[Exception], ...] = tuple(
    err for module in HTTP_MODULES for err in (module.ConnectError, module.ConnectTimeout)
)
ASYNC_CLIENT_TYPES: tuple[type[Any], ...] = tuple(module.AsyncClient for module in HTTP_MODULES)
NON_NETWORK_TRANSPORT_TYPES: tuple[type[Any], ...] = tuple(
    cls for module in HTTP_MODULES for cls in (module.ASGITransport, module.MockTransport)
)
_MODULE_TYPES: tuple[tuple[Any, tuple[type[Any], ...]], ...] = tuple(
    (module, tuple(getattr(module, name) for name in _MODULE_TYPE_NAMES)) for module in HTTP_MODULES
)

if not TYPE_CHECKING:

    class AuthBase(*tuple(module.Auth for module in HTTP_MODULES)):
        """Base auth class compatible with ``httpx`` and installed ``httpx2``."""

    class AsyncTransportBase(*tuple(module.AsyncBaseTransport for module in HTTP_MODULES)):
        """Base async transport class compatible with ``httpx`` and installed ``httpx2``."""

    class AsyncByteStreamBase(*tuple(module.AsyncByteStream for module in HTTP_MODULES)):
        """Base async byte stream class compatible with ``httpx`` and installed ``httpx2``."""

    class TransportErrorBase(*tuple(module.TransportError for module in HTTP_MODULES)):
        """Base transport error class compatible with ``httpx`` and installed ``httpx2``."""


def resolve_http_backend() -> HttpBackend:
    """Resolve and validate ``LITESTAR_MCP_HTTP_BACKEND``, defaulting to ``"httpx"``."""
    raw = os.getenv(_HTTP_BACKEND_ENV_VAR, "httpx")
    normalized = raw.strip().lower()
    if normalized not in _VALID_HTTP_BACKENDS:
        allowed = ", ".join(sorted(_VALID_HTTP_BACKENDS))
        msg = f"Invalid HTTP backend {raw!r} in {_HTTP_BACKEND_ENV_VAR}. Expected one of: {allowed}."
        raise ValueError(msg)
    return cast("HttpBackend", normalized)


def default_http_module() -> Any:
    """Return the configured HTTP client module (``httpx`` or ``httpx2``)."""
    backend = resolve_http_backend()
    try:
        return importlib.import_module(backend)
    except ModuleNotFoundError as exc:
        if exc.name == "httpx2":
            raise MissingDependencyError(package="httpx2", extra="httpx2") from exc
        raise


def http_module_for(*objects: Any) -> Any:
    """Return the HTTP module matching the first unambiguous object, else ``default_http_module()``."""
    for obj in objects:
        if obj is None:
            continue
        matched = [module for module, types in _MODULE_TYPES if isinstance(obj, types)]
        if len(matched) == 1:
            return matched[0]
    return default_http_module()

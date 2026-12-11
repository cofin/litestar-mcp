"""Fail-closed remote MCP proxy factory with SSRF allowlists and header forwarding."""

import contextlib
import inspect
import math
import urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

import anyio
import anyio.to_thread
import httpx2
import msgspec

from litestar_mcp.mcp._network import (
    OutboundURLPolicy,
    URLPolicyError,
    resolve_and_validate_url,
    validate_outbound_url,
)
from litestar_mcp.mcp.bridge import BEARER_TOKEN_PREFIX, DEFAULT_AUTH_HEADER_NAME
from litestar_mcp.mcp.client import MCPStreamableHTTPClient
from litestar_mcp.mcp.providers import ProxyProvider, RemoteMCPClient, ScopedProvider
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS
from litestar_mcp.mcp.transforms import Namespace, Transform

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from litestar_mcp.mcp.bridge import TokenProvider
    from litestar_mcp.mcp.providers import Provider
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "HeaderForwardingPolicy",
    "OutboundURLPolicy",
    "ProxyConfig",
    "ProxyProvider",
    "URLPolicyError",
    "create_proxy",
    "resolve_forwarded_headers",
)

_DEFAULT_TIMEOUT = 30.0
_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400
_FORBIDDEN_HEADERS: frozenset[str] = frozenset(
    {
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
        "accept",
        "content-type",
        "mcp-session-id",
        "mcp-method",
        "mcp-name",
        "mcp-protocol-version",
    }
)


def _is_forbidden_header(lower_name: "str") -> "bool":
    """Return `True` for hop-by-hop, framing, or MCP transport headers."""
    return lower_name in _FORBIDDEN_HEADERS or lower_name.startswith("mcp-param-")


class HeaderForwardingPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Fail-closed policy controlling headers forwarded to an upstream MCP server."""

    allowed_headers: tuple[str, ...] = ()
    """Explicit lowercase names of incoming HTTP headers allowed to pass through."""
    forward_authorization: bool = False
    """Explicit opt-in to forward the caller's incoming `Authorization` header."""
    static_headers: dict[str, str] = msgspec.field(default_factory=dict)
    """Static headers added to every upstream request."""
    auth_header_name: str = DEFAULT_AUTH_HEADER_NAME
    """Target header name used when `token_provider` supplies credentials."""
    token_prefix: str = BEARER_TOKEN_PREFIX
    """Prefix prepended to values returned by `token_provider`."""


class ProxyConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Configuration for a URL-backed remote MCP proxy provider."""

    endpoint: str
    """Remote MCP Streamable HTTP endpoint URL."""
    name: str | None = None
    """Optional logical provider name."""
    url_policy: OutboundURLPolicy = msgspec.field(default_factory=OutboundURLPolicy)
    """Fail-closed SSRF and host allowlist policy."""
    header_policy: HeaderForwardingPolicy = msgspec.field(default_factory=HeaderForwardingPolicy)
    """Fail-closed per-request header forwarding policy."""
    protocol_version: str = MCP_PROTOCOL_VERSION
    """MCP protocol version used for upstream requests."""
    timeout: float = _DEFAULT_TIMEOUT
    """Positive finite request timeout in seconds."""

    def __post_init__(self) -> "None":
        """Validate endpoint, name, protocol version, and timeout invariants."""
        if not isinstance(self.endpoint, str) or not self.endpoint.strip():
            msg = "endpoint must be a non-empty URL string"
            raise ValueError(msg)
        if self.name is not None and (not isinstance(self.name, str) or not self.name.strip()):
            msg = "name must be a non-empty string when provided"
            raise ValueError(msg)
        if not isinstance(self.protocol_version, str) or self.protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
            msg = f"Unsupported MCP protocol version: {self.protocol_version!r}"
            raise ValueError(msg)
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            msg = "timeout must be a positive finite number of seconds"
            raise ValueError(msg)


def _has_forbidden_header_chars(value: "str") -> "bool":
    """Return `True` when `value` contains CR, LF, or NUL control characters."""
    return "\r" in value or "\n" in value or "\x00" in value


def _validate_header_name(name: "Any") -> "str":
    """Validate an outbound HTTP header name against control characters, colons, and whitespace."""
    if not isinstance(name, str):
        msg = f"HTTP header name must be a string, got {type(name).__name__}"
        raise TypeError(msg)
    if (
        not name
        or _has_forbidden_header_chars(name)
        or name != name.strip()
        or ":" in name
        or any(ch.isspace() for ch in name)
    ):
        msg = f"Invalid outbound HTTP header name: {name!r}"
        raise ValueError(msg)
    return name


def _validate_header_value(value: "Any", *, header_name: "str") -> "str":
    """Validate an outbound HTTP header value against CR, LF, and NUL injection."""
    if not isinstance(value, str):
        msg = f"HTTP header {header_name!r} value must be a string, got {type(value).__name__}"
        raise TypeError(msg)
    if _has_forbidden_header_chars(value):
        msg = f"HTTP header {header_name!r} contains disallowed CR/LF or NUL characters"
        raise ValueError(msg)
    return value


def _validate_header_policy(policy: "HeaderForwardingPolicy") -> "frozenset[str]":
    """Validate static `HeaderForwardingPolicy` fields and return normalized allowed header names."""
    raw_allowed: Any = policy.allowed_headers
    if isinstance(raw_allowed, (str, bytes)):
        msg = "allowed_headers must be a tuple of header name strings, not str or bytes"
        raise TypeError(msg)
    allowed_names: set[str] = set()
    for raw_entry in raw_allowed:
        validated_name = _validate_header_name(raw_entry)
        lower_name = validated_name.lower()
        if not _is_forbidden_header(lower_name) and lower_name != "authorization":
            allowed_names.add(lower_name)

    raw_static: Any = policy.static_headers
    if not isinstance(raw_static, Mapping):
        msg = f"static_headers must be a mapping, got {type(raw_static).__name__}"
        raise TypeError(msg)
    for raw_key, raw_val in raw_static.items():
        _validate_header_name(raw_key)
        _validate_header_value(raw_val, header_name=raw_key)

    auth_name = _validate_header_name(policy.auth_header_name)
    if _is_forbidden_header(auth_name.lower()):
        msg = f"auth_header_name cannot target forbidden header {auth_name!r}"
        raise ValueError(msg)
    _validate_header_value(policy.token_prefix, header_name=auth_name)
    return frozenset(allowed_names)


def _set_header_ci(
    resolved: "dict[str, str]",
    key_by_lower: "dict[str, str]",
    name: "str",
    value: "str",
) -> "None":
    """Insert or replace a header case-insensitively without leaving duplicate-case keys."""
    lower = name.lower()
    previous = key_by_lower.get(lower)
    if previous is not None and previous != name:
        resolved.pop(previous, None)
    resolved[name] = value
    key_by_lower[lower] = name


def _extract_connection_tokens(raw_headers: "Mapping[Any, Any]") -> "set[str]":
    """Return lowercase hop-by-hop header names nominated by any incoming `Connection` header."""
    tokens: set[str] = set()
    for raw_key, raw_val in raw_headers.items():
        if isinstance(raw_key, str) and raw_key.lower() == "connection" and isinstance(raw_val, str):
            for token in raw_val.split(","):
                cleaned = token.strip().lower()
                if cleaned:
                    tokens.add(cleaned)
    return tokens


def _collect_incoming_headers(
    raw_headers: "Mapping[Any, Any]",
    *,
    allowed_names: "frozenset[str]",
    forward_authorization: "bool",
) -> "dict[str, str]":
    """Extract and validate permitted incoming HTTP headers while stripping hop-by-hop fields."""
    blocked = _FORBIDDEN_HEADERS | _extract_connection_tokens(raw_headers)
    collected_values: dict[str, list[str]] = {}
    for raw_key, raw_val in raw_headers.items():
        if not isinstance(raw_key, str):
            continue
        lower_key = raw_key.lower()
        if lower_key in blocked or _is_forbidden_header(lower_key):
            continue
        is_allowed = forward_authorization if lower_key == "authorization" else lower_key in allowed_names
        if not is_allowed:
            continue
        _validate_header_name(raw_key)
        validated_val = _validate_header_value(raw_val, header_name=raw_key)
        collected_values.setdefault(lower_key, []).append(validated_val)

    merged: dict[str, str] = {}
    for lower_key, values in collected_values.items():
        if lower_key == "authorization" and len(set(values)) > 1:
            msg = "Ambiguous duplicate incoming Authorization headers cannot be forwarded"
            raise ValueError(msg)
        merged[lower_key] = values[0] if lower_key == "authorization" else ", ".join(values)
    return merged


async def _resolve_token(token_provider: "TokenProvider", *, auth_header_name: "str") -> "str":
    """Invoke a sync or async `TokenProvider` and validate the returned credential string."""
    raw_token: Any
    if inspect.iscoroutinefunction(token_provider):
        async_provider = cast("Callable[[], Awaitable[Any]]", token_provider)
        raw_token = await async_provider()
    else:
        raw_token = await anyio.to_thread.run_sync(token_provider)
    if inspect.isawaitable(raw_token):
        raw_token = await raw_token
    return _validate_header_value(raw_token, header_name=auth_header_name)


async def resolve_forwarded_headers(
    policy: "HeaderForwardingPolicy",
    context: "MCPRequestContext | None",
    *,
    token_provider: "TokenProvider | None" = None,
) -> "dict[str, str]":
    """Resolve per-request outbound HTTP headers for one proxied MCP RPC.

    Applies `policy.static_headers`, explicitly allowlisted incoming headers from
    `context.request`, optional caller `Authorization` forwarding, and optional
    `token_provider` credentials while unconditionally stripping hop-by-hop and
    MCP framing headers and rejecting CR/LF or NUL header injection.

    Args:
        policy: Fail-closed `HeaderForwardingPolicy` governing allowed headers.
        context: Active `MCPRequestContext` carrying the inbound HTTP request, if any.
        token_provider: Optional sync or async callable returning an upstream auth token.

    Returns:
        Isolated dictionary of validated HTTP headers safe for one outbound RPC.

    Raises:
        TypeError: If `policy` or `token_provider` has an invalid type.
        ValueError: If any header name, value, or token contains CR/LF or NUL characters,
            or if `auth_header_name` targets a forbidden header.
    """
    raw_policy: Any = policy
    if not isinstance(raw_policy, HeaderForwardingPolicy):
        msg = f"policy must be a HeaderForwardingPolicy instance, got {type(raw_policy).__name__}"
        raise TypeError(msg)
    raw_token_provider: Any = token_provider
    if raw_token_provider is not None and not callable(raw_token_provider):
        msg = f"token_provider must be callable when provided, got {type(raw_token_provider).__name__}"
        raise TypeError(msg)

    allowed_names = _validate_header_policy(policy)
    resolved: dict[str, str] = {}
    key_by_lower: dict[str, str] = {}

    for static_name, static_val in policy.static_headers.items():
        if _is_forbidden_header(static_name.lower()):
            continue
        _set_header_ci(resolved, key_by_lower, static_name, static_val)

    request_obj = context.request if context is not None else None
    raw_headers: Any = getattr(request_obj, "headers", None) if request_obj is not None else None
    if isinstance(raw_headers, Mapping):
        incoming = _collect_incoming_headers(
            raw_headers,
            allowed_names=allowed_names,
            forward_authorization=policy.forward_authorization,
        )
        for header_name, header_val in incoming.items():
            _set_header_ci(resolved, key_by_lower, header_name, header_val)

    if token_provider is not None:
        token = await _resolve_token(token_provider, auth_header_name=policy.auth_header_name)
        auth_value = f"{policy.token_prefix}{token}"
        _validate_header_value(auth_value, header_name=policy.auth_header_name)
        _set_header_ci(resolved, key_by_lower, policy.auth_header_name, auth_value)

    return resolved


def _build_url_proxy_provider(
    proxy_config: "ProxyConfig",
    *,
    resolved_name: "str",
    token_provider: "TokenProvider | None",
    transport: "httpx2.AsyncBaseTransport | None",
) -> "ProxyProvider":
    """Construct a URL-backed `ProxyProvider` sharing one `httpx2.AsyncClient` pool safely."""
    shared_http_client: httpx2.AsyncClient | None = None
    closed = False

    async def _strip_shared_cookie(request: "httpx2.Request") -> "None":
        if "cookie" in request.headers:
            del request.headers["cookie"]

    async def _on_response(response: "httpx2.Response") -> "None":
        if shared_http_client is not None:
            shared_http_client.cookies.clear()
        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            location = response.headers.get("location", "")
            msg = f"Outbound proxy refused HTTP {response.status_code} redirect"
            if location:
                msg = f"{msg} to {location!r}"
            raise URLPolicyError(msg)

    def _get_shared_client() -> "httpx2.AsyncClient":
        nonlocal shared_http_client
        if closed:
            msg = f"ProxyProvider {resolved_name!r} is closed"
            raise RuntimeError(msg)
        if shared_http_client is None:
            created: httpx2.AsyncClient = httpx2.AsyncClient(
                follow_redirects=False,
                timeout=proxy_config.timeout,
                transport=transport,
                event_hooks={
                    "request": [_strip_shared_cookie],
                    "response": [_on_response],
                },
            )
            shared_http_client = created
        return shared_http_client

    @contextlib.asynccontextmanager
    async def _open_http_client(context: "MCPRequestContext | None") -> "AsyncIterator[RemoteMCPClient]":
        if closed:
            msg = f"ProxyProvider {resolved_name!r} is closed"
            raise RuntimeError(msg)
        forwarded = await resolve_forwarded_headers(
            proxy_config.header_policy,
            context,
            token_provider=token_provider,
        )
        if transport is None:
            await resolve_and_validate_url(proxy_config.endpoint, policy=proxy_config.url_policy)
        http_client: httpx2.AsyncClient = _get_shared_client()
        async with MCPStreamableHTTPClient(
            proxy_config.endpoint,
            client=http_client,
            headers=forwarded,
            protocol_version=proxy_config.protocol_version,
        ) as req_client:
            if proxy_config.protocol_version != MCP_PROTOCOL_VERSION:
                await req_client.initialize()
            yield req_client

    async def _close_shared_client() -> "None":
        nonlocal closed, shared_http_client
        closed = True
        client_to_close = shared_http_client
        shared_http_client = None
        if client_to_close is not None:
            with anyio.CancelScope(shield=True):
                await client_to_close.aclose()

    return ProxyProvider(_open_http_client, name=resolved_name, on_close=_close_shared_client)


def _normalize_allowed_hosts_arg(allowed_hosts: "Sequence[str] | None") -> "tuple[str, ...]":
    """Validate and normalize the optional `allowed_hosts` sequence into lowercase host tuples."""
    if allowed_hosts is None:
        return ()
    if isinstance(allowed_hosts, (str, bytes)):
        msg = "allowed_hosts must be a sequence of host strings, not str or bytes"
        raise TypeError(msg)
    normalized: list[str] = []
    for raw_host in allowed_hosts:
        host_val: Any = raw_host
        if not isinstance(host_val, str):
            msg = f"allowed_hosts entries must be strings, got {type(host_val).__name__}"
            raise TypeError(msg)
        cleaned = host_val.strip().lower()
        if cleaned:
            normalized.append(cleaned)
    return tuple(normalized)


def _resolve_proxy_transforms(
    transforms: "Sequence[Transform] | None",
    namespace: "str | None",
) -> "list[Transform]":
    """Validate optional proxy `transforms` and append `Namespace(namespace)` when configured."""
    raw_transforms: Any = transforms
    composed_transforms: list[Transform] = []
    if raw_transforms is not None:
        if isinstance(raw_transforms, (str, bytes)):
            msg = "transforms must be a sequence of Transform instances, not str or bytes"
            raise TypeError(msg)
        for item in raw_transforms:
            if not isinstance(item, Transform):
                msg = f"transforms entries must implement Transform, got {type(item).__name__}"
                raise TypeError(msg)
            composed_transforms.append(item)
    if namespace is not None:
        composed_transforms.append(Namespace(namespace))
    return composed_transforms


def create_proxy(
    target: "str | RemoteMCPClient",
    *,
    name: "str | None" = None,
    namespace: "str | None" = None,
    allowed_hosts: "Sequence[str] | None" = None,
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
    url_policy: "OutboundURLPolicy | None" = None,
    header_policy: "HeaderForwardingPolicy | None" = None,
    token_provider: "TokenProvider | None" = None,
    protocol_version: "str" = MCP_PROTOCOL_VERSION,
    timeout: "float" = _DEFAULT_TIMEOUT,
    transport: "httpx2.AsyncBaseTransport | None" = None,
    transforms: "Sequence[Transform] | None" = None,
) -> "Provider":
    """Create a fail-closed remote MCP proxy `Provider` with optional transforms and namespacing.

    When `target` is a URL string, validates it immediately against `url_policy`
    (or a fail-closed `OutboundURLPolicy` requiring a non-empty `allowed_hosts`),
    enforces DNS resolution checks before live requests when `transport is None`,
    disables HTTP redirects (`follow_redirects=False`), isolates per-request
    forwarded headers and credentials across concurrent callers, and closes the
    shared `httpx2.AsyncClient` cleanly when `close()` is called.

    When `target` is an existing `RemoteMCPClient`, wraps it directly in a
    `ProxyProvider` without assuming ownership of the caller's client lifecycle.

    Args:
        target: Remote MCP Streamable HTTP endpoint URL or `RemoteMCPClient` instance.
        name: Optional logical provider name.
        namespace: Optional namespace prefix applied as the outermost `Namespace` transform.
        allowed_hosts: Allowed hostnames or `host:port` entries used when `url_policy` is `None`.
        allow_insecure_http: Opt-in to allow plain `http://` URLs when `url_policy` is `None`.
        allow_private_networks: Opt-in to allow loopback and private IPs when `url_policy` is `None`.
        url_policy: Optional explicit `OutboundURLPolicy` overriding shorthand allowlist flags.
        header_policy: Optional `HeaderForwardingPolicy`; defaults to fail-closed empty policy.
        token_provider: Optional sync or async callable injecting upstream auth credentials.
        protocol_version: MCP protocol version used for upstream requests.
        timeout: Positive finite HTTP timeout in seconds.
        transport: Optional custom `httpx2.AsyncBaseTransport` (such as `ASGIStreamingTransport`).
        transforms: Optional ordered inner transforms applied before any `namespace` prefix.

    Returns:
        A `ProxyProvider`, or a `ScopedProvider` wrapping it when `transforms` or `namespace` is set.

    Raises:
        TypeError: If `target`, `allowed_hosts`, `transforms`, `url_policy`, `header_policy`,
            or `token_provider` has an invalid type.
        URLPolicyError: If a URL `target` violates scheme, host allowlist, or SSRF IP rules.
        ValueError: If `name`, `namespace`, `protocol_version`, `timeout`, or static headers are invalid.
    """
    cleaned_name: str | None = None
    if name is not None:
        raw_name: Any = name
        if not isinstance(raw_name, str) or not raw_name.strip():
            msg = "name must be a non-empty string when provided"
            raise ValueError(msg)
        cleaned_name = raw_name.strip()

    composed_transforms = _resolve_proxy_transforms(transforms, namespace)

    proxy: ProxyProvider
    resolved_name: str
    raw_target: Any = target
    if isinstance(raw_target, str):
        if url_policy is not None:
            raw_url_policy: Any = url_policy
            if not isinstance(raw_url_policy, OutboundURLPolicy):
                msg = f"url_policy must be an OutboundURLPolicy instance, got {type(raw_url_policy).__name__}"
                raise TypeError(msg)
            effective_url_policy = url_policy
        else:
            effective_url_policy = OutboundURLPolicy(
                allowed_hosts=_normalize_allowed_hosts_arg(allowed_hosts),
                require_host_allowlist=True,
                allow_insecure_http=allow_insecure_http,
                allow_private_networks=allow_private_networks,
            )

        validate_outbound_url(raw_target, policy=effective_url_policy)

        effective_header_policy = header_policy if header_policy is not None else HeaderForwardingPolicy()
        raw_header_policy: Any = effective_header_policy
        if not isinstance(raw_header_policy, HeaderForwardingPolicy):
            msg = f"header_policy must be a HeaderForwardingPolicy instance, got {type(raw_header_policy).__name__}"
            raise TypeError(msg)
        _validate_header_policy(effective_header_policy)

        raw_token_provider: Any = token_provider
        if raw_token_provider is not None and not callable(raw_token_provider):
            msg = f"token_provider must be callable when provided, got {type(raw_token_provider).__name__}"
            raise TypeError(msg)

        proxy_config = ProxyConfig(
            endpoint=raw_target,
            name=cleaned_name,
            url_policy=effective_url_policy,
            header_policy=effective_header_policy,
            protocol_version=protocol_version,
            timeout=timeout,
        )
        resolved_name = cleaned_name or namespace or urllib.parse.urlsplit(raw_target).hostname or "proxy"
        proxy = _build_url_proxy_provider(
            proxy_config,
            resolved_name=resolved_name,
            token_provider=token_provider,
            transport=transport,
        )
    elif isinstance(raw_target, RemoteMCPClient):
        resolved_name = cleaned_name or namespace or "proxy"
        proxy = ProxyProvider(raw_target, name=resolved_name)
    else:
        msg = f"create_proxy target must be a URL string or RemoteMCPClient, got {type(raw_target).__name__}"
        raise TypeError(msg)

    if composed_transforms:
        return ScopedProvider(proxy, transforms=composed_transforms, name=resolved_name)
    return proxy

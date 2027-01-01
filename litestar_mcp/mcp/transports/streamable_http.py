"""Streamable HTTP outbound MCP client transport wrapping `MCPStreamableHTTPClient`."""

import asyncio
import contextlib
import math
from typing import TYPE_CHECKING, Any

import anyio

from litestar_mcp._http import http_module_for
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError, resolve_and_validate_url, validate_outbound_url
from litestar_mcp.mcp.bridge import BEARER_TOKEN_PREFIX, DEFAULT_AUTH_HEADER_NAME, _TokenProviderAuth
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Self

    import httpx

    from litestar_mcp.mcp.bridge import TokenProvider

__all__ = ("StreamableHTTPTransport",)

_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400


class StreamableHTTPTransport(BaseMCPClientTransport):
    """`MCPClientTransport` wrapper around `MCPStreamableHTTPClient` with URL policy and auth support."""

    endpoint: str
    """Target MCP Streamable HTTP endpoint URL."""

    def __init__(
        self,
        endpoint: "str",
        *,
        client: "httpx.AsyncClient | None" = None,
        transport: "httpx.AsyncBaseTransport | None" = None,
        headers: "Mapping[str, str] | None" = None,
        auth: "httpx.Auth | None" = None,
        token_provider: "TokenProvider | None" = None,
        url_policy: "OutboundURLPolicy | None" = None,
        client_info: "Mapping[str, str] | None" = None,
        max_event_size: "int | None" = 1_048_576,
        protocol_version: "str" = MCP_PROTOCOL_VERSION,
        capabilities: "Mapping[str, Any] | None" = None,
        timeout: "float" = 30.0,
    ) -> "None":
        """Initialize `StreamableHTTPTransport` with validated endpoint, auth, and URL policy options.

        Args:
            endpoint: Target MCP Streamable HTTP endpoint URL.
            client: Optional caller-managed `httpx.AsyncClient` (never closed by this transport).
            transport: Optional `httpx.AsyncBaseTransport` (for example `ASGIStreamingTransport`).
            headers: Optional static HTTP headers merged onto every outbound request.
            auth: Optional `httpx.Auth` implementation (mutually exclusive with `token_provider`).
            token_provider: Optional sync or async bearer token callable (mutually exclusive with `auth`).
            url_policy: Optional fail-closed `OutboundURLPolicy` enforced on `endpoint` and live DNS lookups.
            client_info: Optional `clientInfo` metadata sent during handshake or `2026-07-28` requests.
            max_event_size: Maximum SSE event byte size passed to `MCPStreamableHTTPClient`.
            protocol_version: Target MCP wire protocol version (`2026-07-28` or `2025-*`).
            capabilities: Optional client capabilities advertised during handshake.
            timeout: Positive finite timeout in seconds for locally owned HTTP clients.

        Raises:
            TypeError: If `url_policy` is not an `OutboundURLPolicy` or `token_provider` is not callable.
            URLPolicyError: If `url_policy` is provided and `endpoint` violates scheme, host, or IP rules.
            ValueError: If mutually exclusive client/auth options, invalid `timeout`, empty `endpoint`,
                or an unsupported `protocol_version` are supplied.
        """
        if auth is not None and token_provider is not None:
            msg = "Cannot provide both 'auth' and 'token_provider' to StreamableHTTPTransport"
            raise ValueError(msg)
        if client is not None and (auth is not None or token_provider is not None or transport is not None):
            msg = "Cannot combine a custom 'client' with 'auth', 'token_provider', or 'transport'"
            raise ValueError(msg)
        raw_token_provider: Any = token_provider
        if raw_token_provider is not None and not callable(raw_token_provider):
            msg = f"token_provider must be callable when provided, got {type(raw_token_provider).__name__}"
            raise TypeError(msg)
        raw_url_policy: Any = url_policy
        if raw_url_policy is not None and not isinstance(raw_url_policy, OutboundURLPolicy):
            msg = f"url_policy must be an OutboundURLPolicy instance, got {type(raw_url_policy).__name__}"
            raise TypeError(msg)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            msg = "timeout must be a positive finite number of seconds"
            raise ValueError(msg)
        if not isinstance(protocol_version, str) or protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
            msg = f"Unsupported MCP protocol version: {protocol_version}"
            raise ValueError(msg)
        if url_policy is not None:
            validate_outbound_url(endpoint, policy=url_policy)
        elif not isinstance(endpoint, str) or not endpoint.strip():
            msg = "endpoint must be a non-empty URL string"
            raise ValueError(msg)

        super().__init__(protocol_version=protocol_version)
        self.endpoint = endpoint
        self._custom_client = client
        self._custom_transport = transport
        self._headers: dict[str, str] = dict(headers) if headers is not None else {}
        self._effective_auth: httpx.Auth | None = (
            auth
            if auth is not None
            else (
                _TokenProviderAuth(
                    token_provider, header_name=DEFAULT_AUTH_HEADER_NAME, token_prefix=BEARER_TOKEN_PREFIX
                )
                if token_provider is not None
                else None
            )
        )
        self._url_policy = url_policy
        self._client_info: dict[str, str] | None = dict(client_info) if client_info is not None else None
        self._max_event_size = max_event_size
        self._capabilities: dict[str, Any] | None = dict(capabilities) if capabilities is not None else None
        self._timeout = float(timeout)
        self._owned_http_client: httpx.AsyncClient | None = None
        self._mcp_client: MCPStreamableHTTPClient | None = None
        self._dns_validated = False
        self._lifecycle_gen: int = 0
        self._open_lock = asyncio.Lock()

    @property
    def session_id(self) -> "str | None":
        """Return the active `Mcp-Session-Id` negotiated by a `2025-*` server, if any."""
        return self._mcp_client.session_id if self._mcp_client is not None else None

    async def __aenter__(self) -> "Self":
        """Validate live DNS when required and open the underlying Streamable HTTP client."""
        await self._ensure_open()
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Exit the wrapped client, terminating active sessions, then close any owned HTTP client."""
        await self.close()

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Perform `server/discover` (`2026-07-28`) or `initialize` plus `notifications/initialized` (`2025-*`)."""
        if capabilities is not None:
            self._capabilities = dict(capabilities)
        mcp_client = await self._ensure_open()
        result = await mcp_client.initialize(capabilities=capabilities)
        self.protocol_version = mcp_client.protocol_version
        self.server_capabilities = dict(mcp_client.server_capabilities)
        self.server_info = dict(mcp_client.server_info)
        return result

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send a JSON-RPC 2.0 request over Streamable HTTP and return the result mapping."""
        mcp_client = await self._ensure_open()
        return await mcp_client.request(method, params)

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Send a JSON-RPC 2.0 client notification over Streamable HTTP."""
        mcp_client = await self._ensure_open()
        await mcp_client.notify(method, params)

    async def close(self) -> "None":
        """Exit the wrapped `MCPStreamableHTTPClient` and close any locally owned `httpx.AsyncClient`."""
        self._lifecycle_gen += 1
        mcp_client = self._mcp_client
        owned_http_client = self._owned_http_client
        self._mcp_client = None
        self._owned_http_client = None
        self._dns_validated = False
        with anyio.CancelScope(shield=True):
            try:
                if mcp_client is not None:
                    with contextlib.suppress(URLPolicyError):
                        await mcp_client.__aexit__(None, None, None)
            finally:
                if owned_http_client is not None:
                    await owned_http_client.aclose()

    async def _reject_redirect_response(self, response: "httpx.Response") -> "None":
        """Refuse HTTP 3xx responses so redirects are never followed or parsed as RPC payloads."""
        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            location = response.headers.get("location", "")
            msg = f"Outbound Streamable HTTP transport refused HTTP {response.status_code} redirect"
            if location:
                msg = f"{msg} to {location!r}"
            if self._url_policy is not None:
                raise URLPolicyError(msg)
            raise MCPClientError(msg)

    async def _ensure_open(self) -> "MCPStreamableHTTPClient":
        """Lazily validate live DNS and create the wrapped `MCPStreamableHTTPClient`."""
        existing = self._mcp_client
        if existing is not None:
            return existing
        async with self._open_lock:
            current = self._mcp_client
            if current is not None:
                return current
            gen = self._lifecycle_gen
            if (
                self._url_policy is not None
                and self._custom_transport is None
                and self._custom_client is None
                and not self._dns_validated
            ):
                await resolve_and_validate_url(self.endpoint, policy=self._url_policy)
                if self._lifecycle_gen != gen:
                    msg = "Streamable HTTP transport closed while opening"
                    raise MCPClientError(msg)
                self._dns_validated = True

            created_owned: httpx.AsyncClient | None = None
            active_http_client: httpx.AsyncClient
            if self._custom_client is not None:
                active_http_client = self._custom_client
            elif self._owned_http_client is not None:
                active_http_client = self._owned_http_client
            else:
                created_owned = http_module_for(self._custom_transport, self._effective_auth).AsyncClient(
                    auth=self._effective_auth,
                    follow_redirects=False,
                    timeout=self._timeout,
                    transport=self._custom_transport,
                    event_hooks={"response": [self._reject_redirect_response]},
                )
                active_http_client = created_owned

            mcp_client = MCPStreamableHTTPClient(
                self.endpoint,
                client=active_http_client,
                headers=self._headers,
                client_info=self._client_info,
                max_event_size=self._max_event_size,
                protocol_version=self.protocol_version,
                capabilities=self._capabilities,
            )
            try:
                await mcp_client.__aenter__()
            except BaseException:
                if created_owned is not None:
                    with anyio.CancelScope(shield=True):
                        await created_owned.aclose()
                raise
            if self._lifecycle_gen != gen:
                with anyio.CancelScope(shield=True):
                    try:
                        with contextlib.suppress(URLPolicyError):
                            await mcp_client.__aexit__(None, None, None)
                    finally:
                        if created_owned is not None:
                            await created_owned.aclose()
                msg = "Streamable HTTP transport closed while opening"
                raise MCPClientError(msg)
            if created_owned is not None:
                self._owned_http_client = created_owned
            self._mcp_client = mcp_client
            return mcp_client

"""Backwards-compatible MCP client transport for legacy two-endpoint `/sse` plus `POST` servers."""

import asyncio
import contextlib
import inspect
import ipaddress
import logging
import math
import urllib.parse
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

import anyio
import httpx2
from litestar.exceptions import SerializationException

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import (
    OutboundURLPolicy,
    URLPolicyError,
    resolve_and_validate_url,
    validate_outbound_url,
)
from litestar_mcp.mcp.bridge import (
    BEARER_TOKEN_PREFIX,
    DEFAULT_AUTH_HEADER_NAME,
    _TokenProviderAuth,
)
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from typing_extensions import Self

    from litestar_mcp.mcp.bridge import TokenProvider

__all__ = ("LegacySSEClientTransport",)

_logger = logging.getLogger(__name__)
_DEFAULT_CLIENT_INFO: dict[str, str] = {"name": "litestar-mcp-client", "version": __version__}
_DEFAULT_PROTOCOL_VERSION = "2025-03-26"
_HTTP_DEFAULT_PORT = 80
_HTTPS_DEFAULT_PORT = 443
_MIN_PORT = 1
_MAX_PORT = 65535
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_C1_CONTROL_MAX = 0x9F
_HTTP_SUCCESS_MIN = 200
_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400


def _has_control_or_whitespace(value: "str") -> "bool":
    """Return `True` when `value` contains whitespace or ASCII/C1 control characters."""
    for ch in value:
        code = ord(ch)
        if ch.isspace() or code < _MIN_PRINTABLE_ASCII or _ASCII_DEL <= code <= _C1_CONTROL_MAX:
            return True
    return False


def _validate_positive_finite(value: "Any", name: "str") -> "float":
    """Validate that `value` is a positive finite numeric timeout in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive finite number of seconds"
        raise ValueError(msg)
    return float(value)


def _normalize_hostname(raw_hostname: "str") -> "str":
    """Normalize a parsed URL hostname to lowercase ASCII IDNA and compressed IPv6 form."""
    hostname = raw_hostname.lower()
    if not hostname.isascii():
        try:
            hostname = hostname.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            msg = f"Legacy SSE URL host {raw_hostname!r} is not a valid IDNA hostname"
            raise URLPolicyError(msg) from exc
    if "%" in hostname:
        msg = f"Legacy SSE URL host {hostname!r} contains a disallowed IPv6 zone identifier"
        raise URLPolicyError(msg)
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return hostname
    if isinstance(ip, ipaddress.IPv6Address):
        return ip.compressed
    return str(ip)


def _extract_origin(url: "str") -> "tuple[str, str, int]":
    """Parse an HTTP or HTTPS URL without userinfo and return `(scheme, hostname, effective_port)`."""
    if not isinstance(url, str) or not url or _has_control_or_whitespace(url):
        msg = "Legacy SSE URL must be a non-empty HTTP or HTTPS URL without whitespace or control characters"
        raise URLPolicyError(msg)
    if "#" in url:
        msg = "Legacy SSE URL must not contain a URI fragment"
        raise URLPolicyError(msg)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        msg = f"Invalid legacy SSE URL syntax: {exc}"
        raise URLPolicyError(msg) from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        msg = f"Unsupported legacy SSE URL scheme: {parsed.scheme!r}"
        raise URLPolicyError(msg)
    if not parsed.netloc:
        msg = "Legacy SSE URL must include a valid host"
        raise URLPolicyError(msg)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = "Legacy SSE URL must not contain userinfo credentials"
        raise URLPolicyError(msg)
    if "%" in parsed.netloc or "\\" in parsed.netloc:
        msg = "Legacy SSE URL authority contains disallowed percent or backslash characters"
        raise URLPolicyError(msg)
    try:
        port = parsed.port
    except ValueError as exc:
        msg = f"Legacy SSE URL contains an invalid port: {exc}"
        raise URLPolicyError(msg) from exc
    if port is not None and not (_MIN_PORT <= port <= _MAX_PORT):
        msg = f"Legacy SSE URL port must be between {_MIN_PORT} and {_MAX_PORT}"
        raise URLPolicyError(msg)
    raw_hostname = parsed.hostname
    if not raw_hostname:
        msg = "Legacy SSE URL must include a valid host"
        raise URLPolicyError(msg)
    hostname = _normalize_hostname(raw_hostname)
    effective_port = port if port is not None else (_HTTPS_DEFAULT_PORT if scheme == "https" else _HTTP_DEFAULT_PORT)
    return scheme, hostname, effective_port


def _discard_future(future: "asyncio.Future[dict[str, Any]]") -> "None":
    """Consume any unretrieved exception stored on a discarded pending future."""
    if future.done() and not future.cancelled():
        future.exception()


def _merge_headers(base: "Mapping[str, str]", overrides: "Mapping[str, str]") -> "dict[str, str]":
    """Merge HTTP headers case-insensitively so protocol-required headers override caller defaults."""
    override_keys = {key.lower() for key in overrides}
    merged = {key: value for key, value in base.items() if key.lower() not in override_keys}
    merged.update(overrides)
    return merged


class LegacySSEClientTransport(BaseMCPClientTransport):
    """Backwards-compatible MCP client for two-endpoint `/sse` plus `POST` servers."""

    sse_url: str
    """Initial `GET` Server-Sent Events endpoint URL."""
    post_endpoint: str | None
    """Resolved `POST` message endpoint announced by the server's `event: endpoint` frame."""

    def __init__(
        self,
        sse_url: "str",
        *,
        client: "httpx2.AsyncClient | None" = None,
        transport: "httpx2.AsyncBaseTransport | None" = None,
        headers: "Mapping[str, str] | None" = None,
        auth: "httpx2.Auth | None" = None,
        token_provider: "TokenProvider | None" = None,
        url_policy: "OutboundURLPolicy | None" = None,
        allow_cross_origin_endpoint: "bool" = False,
        client_info: "Mapping[str, str] | None" = None,
        capabilities: "Mapping[str, Any] | None" = None,
        protocol_version: "str" = _DEFAULT_PROTOCOL_VERSION,
        max_event_size: "int | None" = 1_048_576,
        endpoint_timeout: "float" = 15.0,
        request_timeout: "float" = 60.0,
        notification_handler: "Callable[[dict[str, Any]], Awaitable[None] | None] | None" = None,
    ) -> "None":
        """Initialize `LegacySSEClientTransport` with validated SSE endpoint, auth, timeout, and SSRF controls.

        Args:
            sse_url: Initial `GET` SSE stream endpoint URL.
            client: Optional caller-managed `httpx2.AsyncClient` (never closed by this transport).
            transport: Optional `httpx2.AsyncBaseTransport` (for example `ASGIStreamingTransport`).
            headers: Optional static HTTP headers merged onto outbound `GET` and `POST` requests.
            auth: Optional `httpx2.Auth` implementation (mutually exclusive with `token_provider`).
            token_provider: Optional sync or async bearer token callable (mutually exclusive with `auth`).
            url_policy: Optional fail-closed `OutboundURLPolicy` enforced on `sse_url` and `post_endpoint`.
            allow_cross_origin_endpoint: Permit `event: endpoint` targets on a different origin than `sse_url`.
            client_info: Optional `clientInfo` metadata sent during `initialize`.
            capabilities: Optional client capabilities advertised during `initialize`.
            protocol_version: Target legacy MCP protocol version (defaults to `"2025-03-26"`).
            max_event_size: Maximum SSE event byte size passed to `httpx2.EventSource`.
            endpoint_timeout: Positive finite timeout in seconds to receive the initial `event: endpoint` frame.
            request_timeout: Positive finite timeout in seconds to receive each JSON-RPC response.
            notification_handler: Optional sync or async callback invoked for server-push notifications.

        Raises:
            TypeError: If `url_policy`, `token_provider`, or `notification_handler` has an invalid type.
            URLPolicyError: If `sse_url` violates syntax, userinfo, or `url_policy` rules.
            ValueError: If mutually exclusive client/auth options or invalid timeouts, sizes, or URLs are given.
        """
        self._validate_constructor_args(
            client=client,
            transport=transport,
            auth=auth,
            token_provider=token_provider,
            url_policy=url_policy,
            protocol_version=protocol_version,
            max_event_size=max_event_size,
            notification_handler=notification_handler,
        )
        validated_endpoint_timeout = _validate_positive_finite(endpoint_timeout, "endpoint_timeout")
        validated_request_timeout = _validate_positive_finite(request_timeout, "request_timeout")
        if url_policy is not None:
            validate_outbound_url(sse_url, policy=url_policy)
        sse_origin = _extract_origin(sse_url)

        super().__init__(protocol_version=protocol_version)
        self.sse_url = sse_url
        self.post_endpoint = None
        self._sse_origin = sse_origin
        self._custom_client = client
        self._custom_transport = transport
        self._headers: dict[str, str] = dict(headers) if headers is not None else {}
        self._effective_auth: httpx2.Auth | None = (
            auth
            if auth is not None
            else (
                _TokenProviderAuth(
                    token_provider,
                    header_name=DEFAULT_AUTH_HEADER_NAME,
                    token_prefix=BEARER_TOKEN_PREFIX,
                )
                if token_provider is not None
                else None
            )
        )
        self._url_policy = url_policy
        self._allow_cross_origin_endpoint = allow_cross_origin_endpoint
        self._client_info: dict[str, str] = dict(client_info) if client_info is not None else dict(_DEFAULT_CLIENT_INFO)
        self._capabilities: dict[str, Any] = dict(capabilities) if capabilities is not None else {}
        self._max_event_size = max_event_size
        self._endpoint_timeout = validated_endpoint_timeout
        self._request_timeout = validated_request_timeout
        self._notification_handler = notification_handler
        self._owned_http_client: httpx2.AsyncClient | None = None
        self._sse_task: asyncio.Task[None] | None = None
        self._notification_tasks: set[asyncio.Task[None]] = set()
        self._endpoint_ready: asyncio.Event = asyncio.Event()
        self._startup_error: BaseException | None = None
        self._stream_error: Exception | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._dns_validated = False
        self._closing = False
        self._lifecycle_gen: int = 0
        self._open_lock = asyncio.Lock()

    @staticmethod
    def _validate_constructor_args(
        *,
        client: "httpx2.AsyncClient | None",
        transport: "httpx2.AsyncBaseTransport | None",
        auth: "httpx2.Auth | None",
        token_provider: "TokenProvider | None",
        url_policy: "OutboundURLPolicy | None",
        protocol_version: "str",
        max_event_size: "int | None",
        notification_handler: "Callable[[dict[str, Any]], Awaitable[None] | None] | None",
    ) -> "None":
        """Validate mutually exclusive options and scalar argument types for `__init__`."""
        if auth is not None and token_provider is not None:
            msg = "Cannot provide both 'auth' and 'token_provider' to LegacySSEClientTransport"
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
        raw_notification_handler: Any = notification_handler
        if raw_notification_handler is not None and not callable(raw_notification_handler):
            msg = f"notification_handler must be callable when provided, got {type(raw_notification_handler).__name__}"
            raise TypeError(msg)
        if not isinstance(protocol_version, str) or not protocol_version.strip():
            msg = "protocol_version must be a non-empty string"
            raise ValueError(msg)
        if max_event_size is not None and (
            isinstance(max_event_size, bool) or not isinstance(max_event_size, int) or max_event_size <= 0
        ):
            msg = "max_event_size must be a positive integer or None"
            raise ValueError(msg)

    async def __aenter__(self) -> "Self":
        """Open the background SSE stream and wait for the server's `event: endpoint` announcement."""
        await self._ensure_connected()
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Cancel the background SSE stream, fail pending requests, and close locally owned HTTP clients."""
        await self.close()

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Perform the legacy MCP `initialize` handshake followed by `notifications/initialized`."""
        if capabilities is not None:
            self._capabilities = dict(capabilities)
        await self._ensure_connected()
        result = await self.request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": dict(self._capabilities),
                "clientInfo": dict(self._client_info),
            },
        )
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated.strip():
            self.protocol_version = negotiated
        caps = result.get("capabilities")
        self.server_capabilities = dict(caps) if isinstance(caps, dict) else {}
        raw_info = result.get("serverInfo")
        self.server_info = dict(raw_info) if isinstance(raw_info, dict) else {}
        await self.notify("notifications/initialized")
        return result

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send a JSON-RPC 2.0 request over `POST` and resolve via inline `200` JSON or SSE `event: message`."""
        http_client, post_endpoint = await self._ensure_connected()
        if isinstance(self._stream_error, URLPolicyError):
            raise self._stream_error

        req_id = uuid4().hex
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = future
        post_headers = _merge_headers(
            self._headers,
            {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        try:
            response = await self._post_message(http_client, post_endpoint, message, post_headers, method=method)
            if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
                self._raise_for_redirect(response, context=f"posting MCP request {method!r}")
            if response.status_code >= _HTTP_ERROR_MIN:
                self._raise_for_http_error(response, context=f"posting MCP request {method!r}")
            if not (_HTTP_SUCCESS_MIN <= response.status_code < _HTTP_REDIRECT_MIN):
                msg = f"Unexpected HTTP {response.status_code} posting MCP request {method!r}"
                raise MCPClientError(msg)

            inline_result = self._try_extract_inline_response(response, req_id)
            if inline_result is not None:
                return inline_result

            if not future.done() and (
                self._sse_task is None or self._sse_task.done() or self._stream_error is not None
            ):
                raise self._closed_stream_error()
            try:
                return await asyncio.wait_for(future, timeout=self._request_timeout)
            except asyncio.TimeoutError as exc:
                msg = f"Timed out after {self._request_timeout}s waiting for MCP response to {method!r}"
                raise MCPClientError(msg) from exc
        finally:
            self._pending.pop(req_id, None)
            _discard_future(future)

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Send a JSON-RPC 2.0 client notification over `POST`, accepting any `2xx` without waiting on SSE."""
        http_client, post_endpoint = await self._ensure_connected()
        if isinstance(self._stream_error, URLPolicyError):
            raise self._stream_error
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        post_headers = _merge_headers(
            self._headers,
            {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        response = await self._post_message(http_client, post_endpoint, message, post_headers, method=method)
        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            self._raise_for_redirect(response, context=f"posting MCP notification {method!r}")
        if response.status_code >= _HTTP_ERROR_MIN:
            self._raise_for_http_error(response, context=f"posting MCP notification {method!r}")
        if not (_HTTP_SUCCESS_MIN <= response.status_code < _HTTP_REDIRECT_MIN):
            msg = f"Unexpected HTTP {response.status_code} posting MCP notification {method!r}"
            raise MCPClientError(msg)

    async def close(self) -> "None":
        """Cancel the background SSE task inside a shielded scope, fail pending futures, and close owned clients."""
        self._lifecycle_gen += 1
        sse_task = self._sse_task
        owned_http_client = self._owned_http_client
        notification_tasks = list(self._notification_tasks)
        self._closing = True
        self._sse_task = None
        self._owned_http_client = None
        self._notification_tasks.clear()
        self.post_endpoint = None
        self._dns_validated = False
        self._fail_pending_futures(MCPClientError("Legacy SSE transport closed"))
        with anyio.CancelScope(shield=True):
            try:
                tasks_to_cancel: list[asyncio.Task[None]] = []
                for task in (sse_task, *notification_tasks):
                    if task is not None and not task.done():
                        task.cancel()
                        tasks_to_cancel.append(task)
                if tasks_to_cancel:
                    await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
            finally:
                self._startup_error = None
                self._stream_error = None
                self._endpoint_ready = asyncio.Event()
                self._closing = False
                if owned_http_client is not None:
                    await owned_http_client.aclose()

    async def _ensure_connected(self) -> "tuple[httpx2.AsyncClient, str]":
        """Ensure the SSE stream has been opened and the `POST` message endpoint has been validated."""
        existing_endpoint = self.post_endpoint
        if existing_endpoint is not None and self._sse_task is not None:
            active_client = self._custom_client if self._custom_client is not None else self._owned_http_client
            if active_client is not None:
                return active_client, existing_endpoint

        async with self._open_lock:
            existing_endpoint = self.post_endpoint
            if existing_endpoint is not None and self._sse_task is not None:
                active_client = self._custom_client if self._custom_client is not None else self._owned_http_client
                if active_client is not None:
                    return active_client, existing_endpoint

            if self._closing:
                msg = "Legacy SSE transport is closing"
                raise MCPClientError(msg)
            gen = self._lifecycle_gen

            if (
                self._url_policy is not None
                and self._custom_transport is None
                and self._custom_client is None
                and not self._dns_validated
            ):
                await resolve_and_validate_url(self.sse_url, policy=self._url_policy)
                if self._lifecycle_gen != gen or self._closing:
                    msg = "Legacy SSE transport closed while connecting"
                    raise MCPClientError(msg)
                self._dns_validated = True

            self._startup_error = None
            self._stream_error = None
            self._endpoint_ready = asyncio.Event()

            active_http_client: httpx2.AsyncClient
            if self._custom_client is not None:
                active_http_client = self._custom_client
            elif self._owned_http_client is not None:
                active_http_client = self._owned_http_client
            else:
                created_owned = httpx2.AsyncClient(
                    auth=self._effective_auth,
                    follow_redirects=False,
                    timeout=self._request_timeout,
                    transport=self._custom_transport,
                )
                self._owned_http_client = created_owned
                active_http_client = created_owned

            sse_task: asyncio.Task[None] = asyncio.create_task(self._sse_reader_loop(active_http_client))
            self._sse_task = sse_task
            try:
                await self._await_endpoint_ready()
            except BaseException:
                await self.close()
                raise

            if self._lifecycle_gen != gen or self._closing:
                await self.close()
                msg = "Legacy SSE transport closed while connecting"
                raise MCPClientError(msg)

            resolved_endpoint = self.post_endpoint
            if resolved_endpoint is None:
                await self.close()
                msg = "Legacy SSE stream did not announce a message endpoint"
                raise MCPClientError(msg)
            return active_http_client, resolved_endpoint

    async def _await_endpoint_ready(self) -> "None":
        """Await initial `event: endpoint` readiness or re-raise any immediate startup failure."""
        try:
            await asyncio.wait_for(self._endpoint_ready.wait(), timeout=self._endpoint_timeout)
        except asyncio.TimeoutError as exc:
            msg = f"Timed out after {self._endpoint_timeout}s waiting for legacy SSE endpoint event"
            raise MCPClientError(msg) from exc
        if self._startup_error is not None:
            raise self._startup_error
        sse_task = self._sse_task
        if sse_task is not None and sse_task.done() and not sse_task.cancelled():
            task_exc = sse_task.exception()
            if task_exc is not None:
                raise task_exc
        if self.post_endpoint is None:
            msg = "Legacy SSE stream did not announce a message endpoint"
            raise MCPClientError(msg)

    async def _sse_reader_loop(self, http_client: "httpx2.AsyncClient") -> "None":
        """Maintain the persistent `GET` SSE connection and dispatch `endpoint` and `message` frames."""
        stream_headers = _merge_headers(self._headers, {"Accept": "text/event-stream"})
        stream_timeout = httpx2.Timeout(self._request_timeout, read=None)
        failure: Exception | None = None
        try:
            async with http_client.stream(
                "GET",
                self.sse_url,
                headers=stream_headers,
                follow_redirects=False,
                timeout=stream_timeout,
            ) as response:
                if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
                    self._raise_for_redirect(response, context="opening legacy SSE stream")
                if response.status_code >= _HTTP_ERROR_MIN:
                    raw_body = await response.aread()
                    self._raise_for_sse_http_error(response.status_code, raw_body)
                event_source = httpx2.EventSource(response, max_event_size=self._max_event_size)
                async for sse_event in event_source:
                    await self._handle_sse_event(sse_event)
            if self.post_endpoint is None:
                failure = MCPClientError("Legacy SSE stream closed before announcing message endpoint")
            elif not self._closing:
                failure = MCPClientError("Legacy SSE stream closed unexpectedly")
        except asyncio.CancelledError:
            raise
        except (URLPolicyError, MCPClientError) as exc:
            failure = exc
        except (httpx2.HTTPError, SerializationException, OSError, RuntimeError, ValueError) as exc:
            msg = f"Legacy SSE stream failed: {exc}"
            wrapped = MCPClientError(msg)
            wrapped.__cause__ = exc
            failure = wrapped
        finally:
            self._finalize_sse_loop(failure)

    def _finalize_sse_loop(self, failure: "Exception | None") -> "None":
        """Record any startup or mid-stream error, wake waiters, and fail pending RPC futures."""
        if failure is not None:
            if self.post_endpoint is None and self._startup_error is None:
                self._startup_error = failure
            if self._stream_error is None:
                self._stream_error = failure
            if not self._closing:
                self._fail_pending_futures(failure)
        elif not self._closing:
            closed_error = MCPClientError("Legacy SSE stream closed")
            if self._stream_error is None:
                self._stream_error = closed_error
            self._fail_pending_futures(closed_error)
        self._endpoint_ready.set()

    async def _handle_sse_event(self, sse_event: "httpx2.ServerSentEvent") -> "None":
        """Process one SSE event frame from the legacy server stream."""
        event_name = sse_event.event.strip().lower()
        if event_name == "endpoint":
            resolved = await self._validate_post_endpoint(sse_event.data)
            self.post_endpoint = resolved
            self._endpoint_ready.set()
            return
        if event_name != "message" or not sse_event.data or not sse_event.data.strip():
            return
        payload = self._decode_json_payload(sse_event.data)
        if isinstance(payload, dict):
            await self._handle_message_payload(payload)

    async def _handle_message_payload(self, payload: "dict[str, Any]") -> "None":
        """Dispatch a decoded JSON-RPC `event: message` object to notifications or pending futures."""
        if "id" not in payload:
            await self._dispatch_notification(payload)
            return
        if "method" in payload:
            return
        req_id = payload.get("id")
        if not isinstance(req_id, str):
            return
        future = self._pending.get(req_id)
        if future is None or future.done():
            return
        if payload.get("error") is not None:
            future.set_exception(self._build_jsonrpc_error(payload["error"]))
        else:
            result_val = payload.get("result", {})
            future.set_result(result_val if isinstance(result_val, dict) else {})

    async def _validate_post_endpoint(self, raw_endpoint: "str") -> "str":
        """Resolve a server-announced `event: endpoint` URI and enforce origin, userinfo, and SSRF rules."""
        candidate = raw_endpoint.strip()
        if not candidate or _has_control_or_whitespace(candidate):
            msg = "Legacy SSE server announced an empty or invalid endpoint URL"
            raise URLPolicyError(msg)
        resolved = urllib.parse.urljoin(self.sse_url, candidate)
        resolved_origin = _extract_origin(resolved)
        if not self._allow_cross_origin_endpoint and resolved_origin != self._sse_origin:
            msg = (
                f"Legacy SSE endpoint {resolved!r} does not match the origin of {self.sse_url!r}; "
                "set allow_cross_origin_endpoint=True to permit cross-origin endpoints"
            )
            raise URLPolicyError(msg)
        if self._url_policy is not None:
            if self._custom_transport is None and self._custom_client is None:
                await resolve_and_validate_url(resolved, policy=self._url_policy)
            else:
                validate_outbound_url(resolved, policy=self._url_policy)
        return resolved

    async def _dispatch_notification(self, payload: "dict[str, Any]") -> "None":
        """Invoke `notification_handler` safely without interrupting the SSE reader loop."""
        handler = self._notification_handler
        if handler is None:
            return
        try:
            outcome = handler(payload)
            if inspect.isawaitable(outcome):
                task = asyncio.create_task(self._run_async_notification(outcome, payload.get("method")))
                self._notification_tasks.add(task)
                task.add_done_callback(self._notification_tasks.discard)
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Notification handler raised while processing %r", payload.get("method"))

    async def _run_async_notification(self, outcome: "Awaitable[None]", method: "Any") -> "None":
        """Await an async notification handler while isolating user exceptions from the reader loop."""
        try:
            await outcome
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Async notification handler raised while processing %r", method)

    async def _post_message(
        self,
        http_client: "httpx2.AsyncClient",
        post_endpoint: "str",
        message: "dict[str, Any]",
        headers: "dict[str, str]",
        *,
        method: "str",
    ) -> "httpx2.Response":
        """Send an encoded JSON-RPC 2.0 `POST` request with redirects disabled."""
        try:
            return await http_client.post(
                post_endpoint,
                content=encode_json(message),
                headers=headers,
                follow_redirects=False,
                timeout=self._request_timeout,
            )
        except httpx2.HTTPError as exc:
            msg = f"Legacy SSE POST failed for {method!r}: {exc}"
            raise MCPClientError(msg) from exc

    def _try_extract_inline_response(self, response: "httpx2.Response", req_id: "str") -> "dict[str, Any] | None":
        """Return an inline HTTP `200 OK` JSON-RPC result or raise its JSON-RPC error when present."""
        if response.status_code != httpx2.codes.OK or not response.content:
            return None
        content_type = response.headers.get("content-type", "").lower()
        if "application/json" not in content_type:
            return None
        body = self._decode_json_payload(response.content)
        if not isinstance(body, dict):
            return None
        has_error = body.get("error") is not None
        if "result" not in body and not has_error:
            return None
        if body.get("id") != req_id and not (has_error and body.get("id") is None):
            return None
        if has_error:
            raise self._build_jsonrpc_error(body["error"])
        result_val = body.get("result", {})
        return result_val if isinstance(result_val, dict) else {}

    def _closed_stream_error(self) -> "Exception":
        """Return the recorded stream error or a generic closed-stream `MCPClientError`."""
        if self._stream_error is not None:
            return self._stream_error
        return MCPClientError("Legacy SSE stream is closed")

    def _fail_pending_futures(self, exc: "Exception") -> "None":
        """Fail all currently unresolved pending RPC futures with `exc`."""
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(exc)

    @staticmethod
    def _decode_json_payload(raw: "bytes | str") -> "Any":
        """Decode a JSON payload via Litestar's native decoder, converting parse failures to `MCPClientError`."""
        try:
            return decode_json(raw)
        except (SerializationException, ValueError, TypeError) as exc:
            msg = "Invalid JSON payload returned by legacy SSE MCP server"
            raise MCPClientError(msg) from exc

    @staticmethod
    def _build_jsonrpc_error(error_payload: "Any") -> "MCPClientError":
        """Convert a JSON-RPC 2.0 `error` object into `MCPClientError`."""
        if isinstance(error_payload, dict):
            raw_code = error_payload.get("code")
            code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
            return MCPClientError(
                str(error_payload.get("message", "MCP error")),
                code=code,
                data=error_payload.get("data"),
            )
        return MCPClientError(str(error_payload))

    def _raise_for_redirect(self, response: "httpx2.Response", *, context: "str") -> "NoReturn":
        """Raise `URLPolicyError` or `MCPClientError` describing a refused HTTP `3xx` redirect."""
        location = response.headers.get("location", "")
        msg = f"Outbound legacy SSE transport refused HTTP {response.status_code} redirect while {context}"
        if location:
            msg = f"{msg} to {location!r}"
        if self._url_policy is not None:
            raise URLPolicyError(msg)
        raise MCPClientError(msg)

    @classmethod
    def _raise_for_http_error(cls, response: "httpx2.Response", *, context: "str") -> "NoReturn":
        """Raise `MCPClientError` for HTTP `>= 400` `POST` responses, preserving JSON-RPC error envelopes."""
        err_body: Any = None
        if response.content:
            with contextlib.suppress(SerializationException, ValueError, TypeError):
                err_body = decode_json(response.content)
        if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
            raise cls._build_jsonrpc_error(err_body["error"])
        msg = f"HTTP {response.status_code} while {context}"
        raise MCPClientError(msg)

    @classmethod
    def _raise_for_sse_http_error(cls, status_code: "int", raw_body: "bytes") -> "NoReturn":
        """Raise `MCPClientError` for HTTP `>= 400` responses when opening the `GET` SSE stream."""
        err_body: Any = None
        if raw_body:
            with contextlib.suppress(SerializationException, ValueError, TypeError):
                err_body = decode_json(raw_body)
        if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
            err = err_body["error"]
            raw_code = err.get("code")
            code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
            detail = str(err.get("message", "MCP error"))
            msg = f"HTTP {status_code}: {detail}"
            raise MCPClientError(msg, code=code, data=err.get("data"))
        msg = f"HTTP {status_code} opening legacy SSE stream"
        raise MCPClientError(msg)

"""Authenticated Litestar WebSocket proxy controller for external ACP agents."""

import contextlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

import anyio
from litestar import Controller, Router, WebSocket, websocket
from litestar.exceptions import ImproperlyConfiguredException
from litestar.status_codes import WS_1008_POLICY_VIOLATION

from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.routes import (
    WebSocketACPTransport,
    _parse_host_header,
    _validate_host_header,
    _validate_origin_header,
)
from litestar_mcp.core.observability import SpanManager

if TYPE_CHECKING:
    from litestar.types import Guard

    from litestar_mcp.core.observability.config import TelemetryConfig

__all__ = (
    "ACPProxyConfig",
    "ACPProxyController",
    "MCPServerInjector",
    "UpstreamFactory",
    "create_acp_proxy_controller",
    "create_acp_proxy_router",
)

UpstreamFactory = Callable[[WebSocket[Any, Any, Any]], AbstractAsyncContextManager[ACPConnection]]
"""Async context manager factory yielding an upstream `ACPConnection` for an accepted WebSocket."""

MCPServerInjector = Callable[
    [WebSocket[Any, Any, Any]],
    Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]],
]
"""Sync or async callable returning tenant-scoped `mcpServers` entries for a WebSocket connection."""

_SESSION_MCP_METHODS: frozenset[str] = frozenset(
    {
        "session/new",
        "session/load",
        "session/resume",
        "session/fork",
    }
)


@dataclass(slots=True)
class ACPProxyConfig:
    """Configuration for `ACPProxyController` and `create_acp_proxy_controller`."""

    upstream_factory: UpstreamFactory
    """Async context manager factory opening an upstream `ACPConnection` per accepted WebSocket."""
    path: str = "/acp/proxy"
    """Mount path of the ACP proxy WebSocket endpoint. Must be non-empty and start with `/`."""
    allowed_hosts: tuple[str, ...] = ()
    """Optional allowlist of `Host` header values accepted for WebSocket handshakes."""
    allowed_origins: tuple[str, ...] = ()
    """Optional allowlist of exact `Origin` header values accepted for WebSocket handshakes."""
    max_message_bytes: int = 4 * 1024 * 1024
    """Maximum inbound JSON-RPC message size in bytes (defaults to 4 MiB)."""
    guards: Sequence["Guard"] = ()
    """Litestar guards applied to the ACP proxy WebSocket route."""
    auth: Any | None = None
    """Optional authentication policy merged into `opt["auth"]` on the proxy route."""
    route_opt: dict[str, Any] = field(default_factory=dict)
    """Extra Litestar `opt` entries merged onto the proxy route."""
    mcp_server_injector: MCPServerInjector | None = None
    """Optional sync or async callable injecting server-side tenant-scoped `mcpServers`."""
    allow_client_mcp_servers: bool = False
    """Whether to preserve client-supplied `mcpServers` entries instead of stripping them."""
    telemetry: "TelemetryConfig | None" = None
    """Optional OpenTelemetry configuration used by `SpanManager` for proxied turns."""
    agent_name: str = "acp-proxy"
    """Agent name recorded on `acp.proxy.prompt` telemetry spans."""

    def __post_init__(self) -> None:
        if not self.path or not self.path.startswith("/"):
            msg = "path must be a non-empty string starting with '/'"
            raise ImproperlyConfiguredException(msg)
        self.path = self.path.rstrip("/") or "/"
        if isinstance(self.max_message_bytes, bool) or self.max_message_bytes <= 0:
            msg = "max_message_bytes must be a positive integer"
            raise ImproperlyConfiguredException(msg)


def _validate_proxy_headers(socket: WebSocket[Any, Any, Any], config: ACPProxyConfig) -> bool:
    """Validate `Host` and `Origin` headers on an inbound ACP proxy WebSocket handshake."""
    raw_host = (socket.headers.get("host") or "").strip().lower()
    parsed_host = _parse_host_header(raw_host)
    if not _validate_host_header(raw_host, parsed_host, config.allowed_hosts):
        return False
    return _validate_origin_header(socket.headers.get("origin"), parsed_host, config.allowed_origins)


async def _resolve_injected_mcp_servers(
    socket: WebSocket[Any, Any, Any],
    injector: MCPServerInjector | None,
) -> list[dict[str, Any]]:
    """Invoke `mcp_server_injector` (sync or async) and normalize entries to plain dicts."""
    if injector is None:
        return []
    result = injector(socket)
    if inspect.isawaitable(result):
        result = await result
    return [dict(entry) for entry in result]


async def _rewrite_session_mcp_servers(
    socket: WebSocket[Any, Any, Any],
    params: dict[str, Any],
    config: ACPProxyConfig,
) -> dict[str, Any]:
    """Return a copy of session request params with tenant-scoped `mcpServers` enforced."""
    forwarded = dict(params)
    injected = await _resolve_injected_mcp_servers(socket, config.mcp_server_injector)
    if not config.allow_client_mcp_servers:
        forwarded["mcpServers"] = injected
        return forwarded

    if not injected:
        return forwarded

    raw_client_servers = forwarded.get("mcpServers")
    client_entries: list[dict[str, Any]] = []
    if isinstance(raw_client_servers, list):
        injected_names = {entry["name"] for entry in injected if isinstance(entry.get("name"), str)}
        client_entries = [
            dict(entry)
            for entry in raw_client_servers
            if isinstance(entry, Mapping) and entry.get("name") not in injected_names
        ]
    forwarded["mcpServers"] = [*client_entries, *injected]
    return forwarded


async def _forward_client_request(
    socket: WebSocket[Any, Any, Any],
    upstream: ACPConnection,
    config: ACPProxyConfig,
    span_manager: SpanManager,
    method: str,
    params: dict[str, Any],
) -> Any:
    """Forward one client JSON-RPC request upstream with MCP injection and optional tracing."""
    forwarded_params = params
    if method in _SESSION_MCP_METHODS:
        forwarded_params = await _rewrite_session_mcp_servers(socket, params, config)

    if method != "session/prompt":
        return await upstream.send_request(method, forwarded_params)

    raw_session_id = forwarded_params.get("sessionId")
    session_id = raw_session_id if isinstance(raw_session_id, str) else None
    span = span_manager.start_agent_span(
        agent_name=config.agent_name,
        action="acp.proxy.prompt",
        session_id=session_id,
    )
    try:
        with span_manager.use(span):
            result = await upstream.send_request(method, forwarded_params)
    except BaseException as exc:
        span_manager.end_span(span, error=exc if isinstance(exc, Exception) else None)
        raise
    span_manager.end_span(span)
    return result


class _ProxyClientTransport(WebSocketACPTransport):
    """`WebSocketACPTransport` subclass signaling EOF so in-flight proxy turns cancel immediately."""

    __slots__ = ("_on_eof",)

    def __init__(
        self,
        socket: WebSocket[Any, Any, Any],
        *,
        max_message_bytes: int,
        on_eof: Callable[[], None],
    ) -> None:
        super().__init__(socket, max_message_bytes=max_message_bytes)
        self._on_eof = on_eof

    async def receive_message(self) -> bytes | str | None:
        message = await super().receive_message()
        if message is None:
            self._on_eof()
        return message


async def _relay_proxy_session(
    socket: WebSocket[Any, Any, Any],
    config: ACPProxyConfig,
    span_manager: SpanManager,
) -> None:
    """Run a bidirectional JSON-RPC relay between a client WebSocket and an upstream ACPConnection."""
    relay_scope: anyio.CancelScope | None = None

    def _cancel_relay() -> None:
        if relay_scope is not None:
            relay_scope.cancel()

    transport = _ProxyClientTransport(
        socket,
        max_message_bytes=config.max_message_bytes,
        on_eof=_cancel_relay,
    )
    try:
        async with config.upstream_factory(socket) as upstream:

            async def _on_client_request(
                method: str,
                params: dict[str, Any],
                _conn: ACPConnection,
            ) -> Any:
                return await _forward_client_request(socket, upstream, config, span_manager, method, params)

            async def _on_client_notification(
                method: str,
                params: dict[str, Any],
                _conn: ACPConnection,
            ) -> None:
                await upstream.send_notification(method, params)

            downstream = ACPConnection(
                transport,
                on_request=_on_client_request,
                on_notification=_on_client_notification,
                max_message_bytes=config.max_message_bytes,
            )

            async def _on_upstream_request(
                method: str,
                params: dict[str, Any],
                _conn: ACPConnection,
            ) -> Any:
                return await downstream.send_request(method, params)

            async def _on_upstream_notification(
                method: str,
                params: dict[str, Any],
                _conn: ACPConnection,
            ) -> None:
                await downstream.send_notification(method, params)

            setattr(upstream, "_on_request", _on_upstream_request)
            setattr(upstream, "_on_notification", _on_upstream_notification)

            try:
                async with anyio.create_task_group() as task_group:
                    relay_scope = task_group.cancel_scope

                    async def _run_downstream() -> None:
                        try:
                            await downstream.run()
                        finally:
                            task_group.cancel_scope.cancel()

                    async def _run_upstream() -> None:
                        try:
                            await upstream.run()
                        finally:
                            task_group.cancel_scope.cancel()

                    task_group.start_soon(_run_downstream)
                    if getattr(upstream, "_task_group", None) is None:
                        task_group.start_soon(_run_upstream)
            finally:
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await downstream.close()
    finally:
        with anyio.CancelScope(shield=True):
            await transport.close()


class ACPProxyController(Controller):
    """Litestar WebSocket controller proxying ACP JSON-RPC traffic to an upstream agent.

    Subclass directly with `proxy_config = ACPProxyConfig(...)` or construct via
    `create_acp_proxy_controller(config)`.
    """

    path: str = "/acp/proxy"
    """Base mount path for the ACP proxy WebSocket route."""
    proxy_config: ClassVar[ACPProxyConfig | None] = None
    """Proxy configuration governing upstream connection, security, MCP injection, and telemetry."""
    _span_manager: ClassVar[SpanManager | None] = None

    @websocket(path="/")
    async def acp_proxy(self, socket: WebSocket[Any, Any, Any]) -> None:
        """Accept an authenticated ACP WebSocket and relay JSON-RPC frames to the upstream agent."""
        config = self.proxy_config
        if config is None:
            msg = "ACPProxyController requires proxy_config to be configured"
            raise ImproperlyConfiguredException(msg)

        if not _validate_proxy_headers(socket, config):
            await socket.close(code=WS_1008_POLICY_VIOLATION, reason="Disallowed Origin or Host")
            return

        await socket.accept()
        span_manager = self._span_manager or SpanManager(config.telemetry)
        await _relay_proxy_session(socket, config, span_manager)


def create_acp_proxy_controller(config: ACPProxyConfig) -> type[ACPProxyController]:
    """Build a configured `ACPProxyController` subclass from an `ACPProxyConfig`.

    Merges `config.route_opt` and `config.auth` into controller `opt`, attaches
    `config.guards`, and binds `config.path` and a `SpanManager` instance.

    Args:
        config: `ACPProxyConfig` defining upstream factory, security policy, and telemetry.

    Returns:
        Configured `ACPProxyController` subclass ready for Litestar registration.
    """
    merged_opt: dict[str, Any] = dict(config.route_opt)
    if config.auth is not None:
        merged_opt["auth"] = config.auth

    guards = list(config.guards) if config.guards else None
    span_manager = SpanManager(config.telemetry)

    class ConfiguredACPProxyController(ACPProxyController):
        """Configured ACP proxy WebSocket controller."""

        path = config.path
        proxy_config = config
        _span_manager = span_manager

    if guards is not None:
        ConfiguredACPProxyController.guards = guards
    if merged_opt:
        ConfiguredACPProxyController.opt = merged_opt

    return ConfiguredACPProxyController


def create_acp_proxy_router(config: ACPProxyConfig) -> Router:
    """Build a Litestar `Router` mounting a configured `ACPProxyController`.

    Args:
        config: `ACPProxyConfig` defining upstream factory, security policy, and telemetry.

    Returns:
        Configured Litestar `Router` containing the proxy controller.
    """
    return Router(path="/", route_handlers=[create_acp_proxy_controller(config)])

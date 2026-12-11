"""Configuration and fail-closed security policies for the LitestarACP plugin."""

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from litestar.exceptions import ImproperlyConfiguredException

from litestar_mcp.__metadata__ import __version__
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT, validate_stream_cleanup_timeout

if TYPE_CHECKING:
    from collections.abc import Sequence

    from litestar.types import Guard

__all__ = ("ACPConfig", "ACPMCPServerPolicy")


@dataclass(frozen=True, slots=True)
class ACPMCPServerPolicy:
    """Fail-closed policy governing client-supplied `mcpServers` in `session/new` and `session/load`.

    The policy validates the entries a client sends. Accepted servers are not
    connected, and their tools are not added to the turn.
    """

    allow_http: "bool" = False
    """Whether to allow client-supplied `http` and `sse` MCP servers."""
    allow_stdio: "bool" = False
    """Whether to allow client-supplied `stdio` MCP servers."""
    allowed_hosts: "tuple[str, ...]" = ()
    """Lowercase hostnames allowed for client-supplied HTTP or SSE MCP servers."""


@dataclass(slots=True)
class ACPConfig:
    """Configuration for the `LitestarACP` plugin."""

    path: "str" = "/acp"
    """Mount path of the ACP WebSocket endpoint. Must be non-empty and start with `/`."""
    name: "str" = "litestar-acp"
    """Server implementation name advertised in the ACP `initialize` response."""
    version: "str" = __version__
    """Server implementation version advertised in the ACP `initialize` response."""
    allowed_hosts: "tuple[str, ...]" = ()
    """Optional allowlist of `Host` header values accepted for WebSocket handshakes."""
    allowed_origins: "tuple[str, ...]" = ()
    """Optional allowlist of exact `Origin` header values accepted for WebSocket handshakes."""
    max_message_bytes: "int" = 4 * 1024 * 1024
    """Maximum inbound JSON-RPC message size in bytes (defaults to 4 MiB)."""
    max_pending_requests: "int" = 64
    """Maximum concurrent outbound server-to-client RPC requests in flight per connection."""
    client_rpc_timeout: "float" = 60.0
    """Positive finite timeout in seconds for outbound server-to-client RPC requests."""
    session_ttl_seconds: "int" = 3600
    """Positive TTL in seconds applied to persisted ACP session metadata."""
    allow_persistent_approvals: "bool" = False
    """Whether to advertise persistent `allow_always` and `reject_always` permission options."""
    mcp_server_policy: "ACPMCPServerPolicy" = field(default_factory=ACPMCPServerPolicy)
    """Fail-closed policy governing client-supplied `mcpServers`."""
    enable_http_transport: "bool" = False
    """Whether to mount the opt-in Streamable HTTP ACP transport alongside WebSockets."""
    guards: "Sequence[Guard]" = ()
    """Litestar guards applied to the ACP endpoint."""
    auth: "Any | None" = None
    """Optional authentication policy merged into `opt["auth"]` on the ACP route."""
    route_opt: "dict[str, Any]" = field(default_factory=dict)
    """Extra Litestar `opt` entries merged onto the ACP route."""
    include_in_schema: "bool" = False
    """Whether to include ACP HTTP routes in the OpenAPI schema."""
    stream_cleanup_timeout: "float" = DEFAULT_STREAM_CLEANUP_TIMEOUT
    """Positive finite seconds allowed for cooperative stream producer cleanup."""
    store_name: "str | None" = None
    """Optional Litestar `Store` name used to persist `ACPSessionIndex` state."""

    def __post_init__(self) -> "None":
        validate_stream_cleanup_timeout(self.stream_cleanup_timeout)
        if not self.path or not self.path.startswith("/"):
            msg = "path must be a non-empty string starting with '/'"
            raise ImproperlyConfiguredException(msg)
        self.path = self.path.rstrip("/") or "/"
        if isinstance(self.max_message_bytes, bool) or self.max_message_bytes <= 0:
            msg = "max_message_bytes must be a positive integer"
            raise ImproperlyConfiguredException(msg)
        if isinstance(self.max_pending_requests, bool) or self.max_pending_requests <= 0:
            msg = "max_pending_requests must be a positive integer"
            raise ImproperlyConfiguredException(msg)
        if (
            isinstance(self.client_rpc_timeout, bool)
            or not math.isfinite(self.client_rpc_timeout)
            or self.client_rpc_timeout <= 0
        ):
            msg = "client_rpc_timeout must be positive and finite"
            raise ImproperlyConfiguredException(msg)
        if isinstance(self.session_ttl_seconds, bool) or self.session_ttl_seconds <= 0:
            msg = "session_ttl_seconds must be a positive integer"
            raise ImproperlyConfiguredException(msg)

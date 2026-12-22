"""Configuration for the optional A2A adapter."""

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from litestar_mcp.a2a.a2ui import A2AA2UIConfig, normalize_a2a_a2ui_config
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT, validate_stream_cleanup_timeout
from litestar_mcp.core.observability import TelemetryConfig

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from a2a.server.context import ServerCallContext
    from litestar.connection import Request
    from litestar.types import Guard

    from litestar_mcp.a2a.file_uri_policy import FileUriPolicy


@dataclass(frozen=True)
class A2AConfig:
    """Configure the Litestar routes wrapping the official A2A SDK.

    The context builder receives the request and prepared SDK context, including
    the requested tenant and protocol metadata. It may asynchronously authorize
    that tenant and return an authorized context; request values never overwrite
    its result.

    Handlers report extension activation through the context state's
    `a2a_activated_extensions` set of requested, advertised URI strings. Set it
    before returning a result or yielding the first stream event: response
    headers cannot reflect later activation.

    `stream_cleanup_timeout` bounds the wait for cooperative producer cleanup
    after a response ends. It must be positive and finite; expiry is logged as
    incomplete cleanup. Application finalizers must themselves tolerate cancellation.
    """

    path: str = "/a2a"
    """Mount path of the A2A JSON-RPC route. Must start with `/`; a trailing slash is removed."""
    agent_card_path: str = "/.well-known/agent-card.json"
    """Path that serves the agent card. Must start with `/`; a trailing slash is removed."""
    guards: "Sequence[Guard]" = ()
    """Litestar guards applied to the JSON-RPC route. The agent card route is public."""
    auth: Any | None = None
    """Optional authentication policy merged into `opt["auth"]` on the JSON-RPC and HTTP+JSON routes."""
    route_opt: dict[str, Any] = field(default_factory=dict)
    """Extra `opt` entries merged into the JSON-RPC and HTTP+JSON routes, for example an authentication policy."""
    agent_card_route_opt: dict[str, Any] = field(default_factory=dict)
    """Extra `opt` entries merged into the public agent card route."""
    tenant_header: str | None = "X-A2A-Tenant"
    """Optional HTTP header name used as a fallback tenant source when neither the request payload nor the URL path specifies a tenant."""
    enable_http_json: bool = True
    """Mount HTTP+JSON REST routes for A2A 1.0 and 0.3 alongside the JSON-RPC route."""
    context_builder: "Callable[[Request[Any, Any, Any], ServerCallContext], ServerCallContext | Awaitable[ServerCallContext]] | None" = None
    """Optional `(request, context)` callback that authorizes the prepared SDK call context and returns it, directly or as an awaitable."""
    include_in_schema: bool = False
    """Include A2A routes in the OpenAPI schema."""
    agent_card_max_age: int = 300
    """`Cache-Control` `max-age` for the agent card, in seconds. Must not be negative."""
    stream_cleanup_timeout: float = DEFAULT_STREAM_CLEANUP_TIMEOUT
    """Seconds to wait for producer cleanup after a response ends."""
    a2ui: "bool | A2AA2UIConfig | None" = None
    """Optional A2UI v1.0 A2A extension configuration (`True` enables defaults, `A2AA2UIConfig` customizes catalogs and required status)."""
    file_uri_policy: "FileUriPolicy | None" = None
    """Optional policy validating inbound A2A file-URI parts; defaults to fail-closed `FileUriPolicy()`."""
    max_tasks: int = 1024
    """Maximum number of tasks retained per owner in the default `BoundedInMemoryTaskStore`."""
    task_ttl_seconds: float = 3600.0
    """Time-to-live in seconds for tasks retained in the default `BoundedInMemoryTaskStore`."""
    telemetry: "TelemetryConfig | None" = None
    """Optional OpenTelemetry tracing for A2A requests when `LitestarA2A` receives an `AgentExecutor`."""

    def __post_init__(self) -> None:
        validate_stream_cleanup_timeout(self.stream_cleanup_timeout)
        normalize_a2a_a2ui_config(self.a2ui)
        raw_telemetry: object = self.telemetry
        if raw_telemetry is not None and not isinstance(raw_telemetry, TelemetryConfig):
            msg = f"telemetry must be a TelemetryConfig instance or None, got {type(raw_telemetry).__name__}"
            raise TypeError(msg)
        if isinstance(self.max_tasks, bool) or self.max_tasks <= 0:
            msg = "max_tasks must be a positive integer"
            raise ValueError(msg)
        if (
            isinstance(self.task_ttl_seconds, bool)
            or not math.isfinite(self.task_ttl_seconds)
            or self.task_ttl_seconds <= 0
        ):
            msg = "task_ttl_seconds must be positive and finite"
            raise ValueError(msg)
        for name, value in (("path", self.path), ("agent_card_path", self.agent_card_path)):
            if not value.startswith("/"):
                msg = f"{name} must start with '/'"
                raise ValueError(msg)
        object.__setattr__(self, "path", self.path.rstrip("/") or "/")
        object.__setattr__(self, "agent_card_path", self.agent_card_path.rstrip("/") or "/")
        if self.agent_card_max_age < 0:
            msg = f"agent_card_max_age must not be negative, got {self.agent_card_max_age}"
            raise ValueError(msg)

    @property
    def a2ui_config(self) -> "A2AA2UIConfig | None":
        """Return the normalized A2UI v1.0 A2A extension configuration, if enabled."""
        return normalize_a2a_a2ui_config(self.a2ui)

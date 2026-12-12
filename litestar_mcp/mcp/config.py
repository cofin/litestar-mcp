"""Configuration for Litestar MCP Plugin."""

import math
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from litestar import Request  # noqa: TC002
from litestar.stores.base import Store  # noqa: TC002

from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT, validate_stream_cleanup_timeout
from litestar_mcp.core.observability.config import TelemetryConfig
from litestar_mcp.core.sse import LOG_LEVEL_SEVERITY, MCP_LOG_LEVELS, MCPLogLevel, validate_log_level
from litestar_mcp.mcp.auth.models import OAuthAuthConfig
from litestar_mcp.mcp.request_state import MCPRequestStateConfig
from litestar_mcp.mcp.skills import SkillSource, _normalize_exclude_skills
from litestar_mcp.mcp.tasks import MCPTaskExecutor  # noqa: TC001
from litestar_mcp.mcp.ui.a2ui import A2UI_EXTENSION, A2UI_MIME_TYPE, A2UIConfig, normalize_a2ui_config

if TYPE_CHECKING:
    from litestar_mcp.core.jsonrpc import JSONRPCMiddleware
    from litestar_mcp.mcp.providers import Provider
    from litestar_mcp.mcp.transforms import Transform

__all__ = (
    "A2UI_EXTENSION",
    "A2UI_MIME_TYPE",
    "LOG_LEVEL_SEVERITY",
    "MCP_LOG_LEVELS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "UI_EXTENSION",
    "UI_MIME_TYPE",
    "A2UIConfig",
    "AfterToolCallHook",
    "BeforeToolCallHook",
    "MCPConfig",
    "MCPLogLevel",
    "MCPOptKeys",
    "MCPRequestStateConfig",
    "MCPSkillsConfig",
    "MCPTaskConfig",
    "normalize_a2ui_config",
    "normalize_task_config",
    "validate_log_level",
)

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26")
"""Supported MCP wire protocol revisions ordered from newest to oldest."""

UI_EXTENSION: str = "io.modelcontextprotocol/ui"
"""SEP-1865 MCP Apps extension capability identifier."""

UI_MIME_TYPE: str = "text/html;profile=mcp-app"
"""Default MIME type advertised for SEP-1865 MCP Apps HTML resources."""


class BeforeToolCallHook(Protocol):
    """Callback invoked before an MCP ``tools/call`` dispatch."""

    def __call__(
        self,
        tool_name: "str",
        arguments: "dict[str, Any]",
        request: "Request[Any, Any, Any]",
        /,
    ) -> "Awaitable[None] | None":
        """Observe a tool call before guards and handler execution."""


class AfterToolCallHook(Protocol):
    """Callback invoked after an MCP ``tools/call`` dispatch."""

    def __call__(
        self,
        tool_name: "str",
        arguments: "dict[str, Any]",
        request: "Request[Any, Any, Any]",
        /,
        *,
        result: "Any",
        exception: "Exception | None",
        duration: "float",
    ) -> "Awaitable[None] | None":
        """Observe a completed, failed, or rejected tool call."""


@dataclass(frozen=True)
class MCPOptKeys:
    """Configurable names for the ``handler.opt`` keys read by the plugin.

    Downstream apps can rename any key to avoid collisions with other plugins
    or app-specific conventions. All fields default to ``mcp_<purpose>`` and
    the pattern mirrors ``litestar.security.jwt.auth.JWTAuth.exclude_opt_key``.
    """

    tool: "str" = "mcp_tool"
    """Opt key that marks a route handler as an MCP tool (`handler.opt[tool] = "<tool-name>"`, or `True` to use the handler function name)."""
    resource: "str" = "mcp_resource"
    """Opt key that marks a route handler as an MCP resource."""
    resource_uri: "str" = "mcp_resource_uri"
    """Opt key that carries a concrete resource URI override."""
    resource_mime_type: "str" = "mcp_resource_mime_type"
    """Opt key that carries the resource MIME type for list responses and binary `resources/read` fallbacks."""
    resource_template: "str" = "mcp_resource_template"
    """Opt key that carries an RFC 6570 Level 1 URI template for the resource."""
    required_client_capabilities: "str" = "mcp_required_client_capabilities"
    """Opt key declaring standard client capabilities required before a tool may be invoked."""
    task_input_before_start: "str" = "mcp_task_input_before_start"
    """Opt key selecting a synchronous MRTR input round before task creation."""
    prompt: "str" = "mcp_prompt"
    """Opt key that marks a route handler as an MCP prompt (`handler.opt[prompt] = "<prompt-name>"`)."""
    description: "str" = "mcp_description"
    """Opt key overriding the tool description (`handler.opt[description] = "LLM prose"`)."""
    resource_description: "str" = "mcp_resource_description"
    """Opt key overriding the resource description, kept distinct from `description` for dual-role handlers."""
    prompt_description: "str" = "mcp_prompt_description"
    """Opt key overriding the prompt description."""
    prompt_title: "str" = "mcp_prompt_title"
    """Opt key overriding the prompt title."""
    prompt_arguments: "str" = "mcp_prompt_arguments"
    """Opt key overriding the prompt argument list (`list[dict]` matching the decorator's `arguments=` param)."""
    prompt_icons: "str" = "mcp_prompt_icons"
    """Opt key overriding the prompt icons list (`list[dict]` matching the decorator's `icons=` param)."""
    agent_instructions: "str" = "mcp_agent_instructions"
    """Opt key for the `## Instructions` section."""
    when_to_use: "str" = "mcp_when_to_use"
    """Opt key for the `## When to use` section."""
    returns: "str" = "mcp_returns"
    """Opt key for the `## Returns` section."""
    annotations: "str" = "mcp_annotations"
    """Opt key carrying MCP `ToolAnnotations` mapping."""
    read_only: "str" = "mcp_read_only"
    """Opt key shorthand setting `annotations.readOnlyHint`."""
    task_support: "str" = "mcp_task_support"
    """Opt key declaring MCP Tasks support mode (`optional`, `required`, `forbidden`, or soft aliases)."""
    task: "str" = "mcp_task"
    """Short alias opt key for `task_support`."""
    queue: "str" = "mcp_queue"
    """Opt key overriding the target `litestar-queues` queue name for task-augmented tool execution (or `False` / `"in_process"` to force in-process execution)."""
    output_schema: "str" = "mcp_output_schema"
    """Opt key carrying an explicit tool output schema mapping or boolean synthesis toggle."""
    tool_title: "str" = "mcp_tool_title"
    """Opt key overriding the human-readable tool title."""
    tool_icons: "str" = "mcp_tool_icons"
    """Opt key overriding the tool icons list (`list[dict]`)."""
    tool_meta: "str" = "mcp_tool_meta"
    """Opt key carrying MCP `_meta` descriptor metadata for a tool."""
    resource_title: "str" = "mcp_resource_title"
    """Opt key overriding the human-readable resource or resource template title."""
    resource_icons: "str" = "mcp_resource_icons"
    """Opt key overriding the resource or resource template icons list (`list[dict]`)."""
    resource_meta: "str" = "mcp_resource_meta"
    """Opt key carrying MCP `_meta` descriptor metadata for a resource or resource template."""
    prompt_meta: "str" = "mcp_prompt_meta"
    """Opt key carrying MCP `_meta` descriptor metadata for a prompt."""
    version: "str" = "mcp_version"
    """Shared opt key carrying a primitive version string (`handler.opt[version] = "1.0.0"`)."""
    tool_version: "str" = "mcp_tool_version"
    """Opt key carrying a tool-specific version string, taking precedence over `version`."""
    resource_version: "str" = "mcp_resource_version"
    """Opt key carrying a resource or resource template version string, taking precedence over `version`."""
    prompt_version: "str" = "mcp_prompt_version"
    """Opt key carrying a prompt-specific version string, taking precedence over `version`."""

    def for_field(self, field_name: "str", kind: "Literal['tool', 'resource', 'prompt']") -> "str":
        """Return the opt key for `(field_name, kind)`.

        Role-scoped fields (`description`, `title`, `icons`, `meta`, and
        `version`) resolve to dedicated tool, resource, or prompt keys so a
        single route handler exposing multiple MCP primitives keeps each role's
        overrides isolated. All other fields resolve directly via attribute
        lookup.
        """
        lookup: dict[tuple[str, str], str] = {
            ("description", "tool"): self.description,
            ("description", "resource"): self.resource_description,
            ("description", "prompt"): self.prompt_description,
            ("title", "tool"): self.tool_title,
            ("title", "resource"): self.resource_title,
            ("title", "prompt"): self.prompt_title,
            ("icons", "tool"): self.tool_icons,
            ("icons", "resource"): self.resource_icons,
            ("icons", "prompt"): self.prompt_icons,
            ("meta", "tool"): self.tool_meta,
            ("meta", "resource"): self.resource_meta,
            ("meta", "prompt"): self.prompt_meta,
            ("version", "tool"): self.tool_version,
            ("version", "resource"): self.resource_version,
            ("version", "prompt"): self.prompt_version,
        }
        mapped = lookup.get((field_name, kind))
        if mapped is not None:
            return mapped
        value: str = getattr(self, field_name)
        return value


@dataclass
class MCPTaskConfig:
    """Configuration for the opt-in MCP Tasks extension."""

    store: "Store | None" = None
    """Litestar `Store` persisting task records; defaults to an in-memory store."""
    default_ttl_ms: "int" = 300_000
    """TTL in milliseconds applied when a client does not request one."""
    max_ttl_ms: "int" = 3_600_000
    """Upper bound in milliseconds for client-requested TTLs."""
    poll_interval_ms: "int" = 1_000
    """Poll interval in milliseconds advertised on task records."""
    status_callback: "Callable[[Any], Awaitable[None]] | None" = None
    """Optional coroutine invoked with every task status transition."""
    if TYPE_CHECKING:
        executor: "MCPTaskExecutor | Literal['in_process', False] | None" = None
        """Executor for task-augmented tool calls. `None` selects `QueueTaskExecutor` with a `QueuePlugin` that has no scoped dependency provider. Pass `"in_process"` or `False` to use the built-in runner."""
    else:
        executor: "MCPTaskExecutor | None" = None
        """Executor for task-augmented tool calls. `None` selects `QueueTaskExecutor` with a `QueuePlugin` that has no scoped dependency provider. Pass `"in_process"` or `False` to use the built-in runner."""
    max_tasks_per_owner: "int" = 1024
    """Maximum number of task identifiers retained per owner in the task listing index."""

    def __post_init__(self) -> "None":
        if isinstance(self.default_ttl_ms, bool) or self.default_ttl_ms < 0:
            msg = "default_ttl_ms must be non-negative"
            raise ValueError(msg)
        if isinstance(self.max_ttl_ms, bool) or self.max_ttl_ms < self.default_ttl_ms:
            msg = "max_ttl_ms must be greater than or equal to default_ttl_ms"
            raise ValueError(msg)
        if isinstance(self.poll_interval_ms, bool) or self.poll_interval_ms <= 0:
            msg = "poll_interval_ms must be positive"
            raise ValueError(msg)
        if isinstance(self.max_tasks_per_owner, bool) or self.max_tasks_per_owner <= 0:
            msg = "max_tasks_per_owner must be positive"
            raise ValueError(msg)
        raw_executor: Any = self.executor
        if raw_executor is True or (isinstance(raw_executor, str) and raw_executor != "in_process"):
            msg = 'executor must be None, False, "in_process", or an MCPTaskExecutor instance'
            raise ValueError(msg)
        disable_auto = raw_executor in (False, "in_process")
        self._disable_auto_executor: bool = disable_auto
        if disable_auto:
            self.executor = None


def normalize_task_config(value: "bool | MCPTaskConfig | None") -> "MCPTaskConfig | None":
    """Normalize task configuration into a concrete config object."""
    if value is False or value is None:
        return None
    if value is True:
        return MCPTaskConfig()
    return value


@dataclass
class MCPSkillsConfig:
    """Configuration for the opt-in Skills over MCP extension."""

    paths: "Sequence[Path]" = ()
    """Directories whose immediate child folders containing a `SKILL.md` file are served as MCP skills (entries are normalized with `pathlib.Path`; optional when `sources` is non-empty)."""
    directory_read: "bool" = True
    """Whether to advertise and serve `resources/directory/read`."""
    max_files_per_skill: "int" = 512
    """Maximum files, including `SKILL.md`, one filesystem skill may contain before it is rejected at startup."""
    max_bytes_per_skill: "int" = 16_777_216
    """Maximum total byte size of one filesystem skill's files before it is rejected at startup."""
    sources: "Sequence[SkillSource]" = ()
    """Async, request-aware `SkillSource` instances composed after any `paths` source."""
    expose_as_prompts: "bool" = False
    """Whether skills are projected as read-only MCP prompts when no `@mcp.prompt` collides."""
    list_changed: "bool" = True
    """Whether to advertise `listChanged` on the skills capability extension."""
    exclude_skills: "Collection[str]" = frozenset()
    """Skill directory names skipped when scanning filesystem `paths` (normalized to a `frozenset[str]`)."""

    def __post_init__(self) -> "None":
        """Validate and normalize skill directory paths, sources, exclusions, and size bounds."""
        bare_paths = isinstance(self.paths, (str, bytes))
        if bare_paths:
            msg = "paths must be a sequence of paths, not a single string; pass [path] instead"
            raise ValueError(msg)
        self.paths = tuple(Path(path) for path in self.paths)
        self.exclude_skills = _normalize_exclude_skills(self.exclude_skills)
        raw_sources: object = self.sources
        if isinstance(raw_sources, (str, bytes)):
            msg = "sources must be a sequence of SkillSource instances"
            raise TypeError(msg)
        for source in cast("Sequence[object]", raw_sources):
            if not isinstance(source, SkillSource):
                msg = f"Every entry in sources must satisfy the SkillSource protocol, got {source!r}"
                raise TypeError(msg)
        self.sources = tuple(self.sources)
        if not self.paths and not self.sources:
            msg = "MCPSkillsConfig requires at least one entry in paths or sources"
            raise ValueError(msg)
        if isinstance(self.max_files_per_skill, bool) or self.max_files_per_skill <= 0:
            msg = "max_files_per_skill must be positive"
            raise ValueError(msg)
        if isinstance(self.max_bytes_per_skill, bool) or self.max_bytes_per_skill <= 0:
            msg = "max_bytes_per_skill must be positive"
            raise ValueError(msg)


@dataclass
class MCPConfig:
    """Configuration for the Litestar MCP Plugin.

    The plugin uses Litestar's opt attribute to discover routes marked for MCP exposure.
    Server name and version are derived from the Litestar app's OpenAPI configuration.
    """

    base_path: "str" = "/mcp"
    """Base path for MCP API endpoints."""
    include_in_schema: "bool" = False
    """Whether to include MCP routes in OpenAPI schema generation."""
    name: "str | None" = None
    """Optional override for server name; defaults to the OpenAPI title."""
    instructions: "str | None" = None
    """Optional server-level instructions returned in the MCP `initialize` response."""
    guards: "list[Any] | None" = None
    """Optional list of Litestar guards protecting MCP endpoints."""
    allowed_origins: "list[str] | None" = None
    """Exact additional `Origin` values to accept alongside the request origin."""
    include_operations: "list[str] | None" = None
    """Optional allowlist of operation names to expose over MCP."""
    exclude_operations: "list[str] | None" = None
    """Optional denylist of operation names to hide from MCP."""
    include_tags: "list[str] | None" = None
    """Optional allowlist of route handler tags to expose over MCP."""
    exclude_tags: "list[str] | None" = None
    """Optional denylist of route handler tags to hide from MCP."""
    tasks: "bool | MCPTaskConfig | None" = None
    """Optional task configuration or `True` to enable the default in-memory task implementation."""
    skills: "MCPSkillsConfig | None" = None
    """Optional Skills over MCP configuration; `None` leaves the extension disabled."""
    opt_keys: "MCPOptKeys" = field(default_factory=MCPOptKeys)
    """Configurable `handler.opt` key names inspected by the plugin."""
    cache_ttl_ms: "int" = 0
    """Cache duration in milliseconds for list responses (`0` disables caching)."""
    cache_scope: "Literal['private', 'public']" = "private"
    """Cache visibility scope (`"private"` or `"public"`)."""
    subscription_max_streams: "int" = 10_000
    """Maximum concurrent SSE subscription streams permitted by the server."""
    subscription_keepalive_seconds: "float" = 15.0
    """Keep-alive ping interval in seconds for active SSE subscription streams."""
    stream_queue_capacity: "int" = 256
    """Maximum queued notifications per stream before producers await capacity."""
    stream_cleanup_timeout: "float" = DEFAULT_STREAM_CLEANUP_TIMEOUT
    """Positive finite seconds allowed for cooperative progress producer cleanup after its response ends."""
    subscription_channels: "Any | None" = None
    """Optional Litestar `ChannelsPlugin` backend used for cross-worker fan-out on the internal `MCP_SUBSCRIPTION_BROKER_CHANNEL` (`"litestar-mcp-subscriptions"`) topic; keep this internal topic separate from client-facing AsyncAPI channels when pairing with `litestar-asyncapi`."""
    list_page_size: "int" = 100
    """Positive integer page size for `tools/list`, `resources/list`, `resources/templates/list`, `skills/list`, `prompts/list`, and `resources/directory/read`."""
    before_tool_call: "BeforeToolCallHook | None" = None
    """Optional callback invoked once before each `tools/call` dispatch, after the synthesized request is built and before guards run."""
    after_tool_call: "AfterToolCallHook | None" = None
    """Optional callback invoked once after each `tools/call` dispatch with either the result or exception and elapsed duration in seconds."""
    max_blob_bytes: "int | None" = 25 * 1024 * 1024
    """Maximum raw byte length for base64-embedded MCP blobs (`None` disables the cap)."""
    route_opt: "dict[str, Any] | None" = None
    """Optional Litestar `opt` entries inherited by the MCP router's POST, GET, and DELETE routes."""
    prompt_controllers: "Sequence[type[Any] | Any]" = ()
    """Optional sequence of `PromptController` classes or instances to register on startup."""
    skill_controllers: "Sequence[type[Any] | Any]" = ()
    """Optional sequence of `SkillController` classes or instances to register on startup."""
    infer_http_method_annotations: "bool" = True
    """Automatically infer default MCP `ToolAnnotations` hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`) from the route handler's HTTP method when not explicitly overridden."""
    max_tool_description_length: "int | None" = None
    """Optional maximum character length for tool descriptions enforced during tool-spec validation."""
    max_param_description_length: "int | None" = None
    """Optional maximum character length for input parameter and nested `inputSchema` descriptions enforced during tool-spec validation."""
    max_output_field_description_length: "int | None" = None
    """Optional maximum character length for output field and nested `outputSchema` descriptions enforced during tool-spec validation."""
    auth: "Any | None" = None
    """Optional route authentication policy merged into the mounted MCP router's `opt["auth"]` (for example `litestar_security.required(...)`)."""
    auto_output_schema: "bool" = False
    """Automatically synthesize `outputSchema` from tool return annotations when no explicit override is set."""
    ui_mime_types: "Sequence[str] | None" = None
    """Optional explicit sequence of MIME types advertised under `capabilities.extensions["io.modelcontextprotocol/ui"].mimeTypes`; `None` auto-detects from registered UI resources, and `()` disables advertisement."""
    a2ui: "bool | A2UIConfig | None" = None
    """Optional A2UI v1.0 extension configuration (`None` auto-detects from registered `a2ui://` resources and `_meta["org.a2ui/ui"]` tools, `True` enables defaults, `False` disables advertisement)."""
    enable_get_sse: "bool" = True
    """Whether to serve server-initiated `GET` SSE notification streams on `base_path` for pre-`2026-07-28` MCP clients."""
    session_ttl_seconds: "float" = 3600.0
    """Positive finite TTL in seconds applied to persisted `Mcp-Session-Id` session records."""
    subscription_authorizer: "Callable[[Request[Any, Any, Any], str], Awaitable[bool] | bool] | None" = None
    """Optional sync or async predicate `(request, uri) -> bool` gating resource subscriptions and update delivery."""
    logging: "bool" = True
    """Whether to advertise `capabilities.logging`, handle `logging/setLevel`, and emit `notifications/message` events."""
    default_log_level: "str" = "info"
    """Initial RFC 5424 severity threshold applied to new sessions and log subscriptions before `logging/setLevel` overrides it."""
    filter_app_only_tools: "bool" = False
    """Whether `tools/list` omits SEP-1865 app-only tools (`_meta.ui.visibility` without `"model"`) when an initialized caller omits `io.modelcontextprotocol/ui` capabilities (`tools/call` stays callable)."""
    allowed_hosts: "list[str] | None" = None
    """Optional allowlist of lowercase `Host` header entries (`host`, `host:port`, or `hostname:*` including bracketed IPv6 `[::1]:*`) enforced on MCP endpoints for DNS rebinding protection."""
    max_subscriptions_per_session: "int" = 1024
    """Maximum number of resource subscriptions stored per session and filter entries accepted per `subscriptions/listen` request."""
    tool_request_state: "MCPRequestStateConfig | None" = None
    """Protect inline tool continuations with expiring, single-use server state when configured."""
    oauth: "OAuthAuthConfig | None" = None
    """Optional OAuth 2.1 resource server, RFC 9728 metadata, and proxy configuration."""
    completions: "Sequence[Any]" = ()
    """Ordered sequence of completion callables or completion registration objects."""
    if TYPE_CHECKING:
        middleware: "Sequence[JSONRPCMiddleware]" = ()
        """Ordered sequence of async JSON-RPC middleware wrapping `JSONRPCRouter.dispatch`."""
        telemetry: "TelemetryConfig | None" = None
        """Optional OpenTelemetry span configuration automatically wired via `TelemetryMiddleware` when enabled."""
        providers: "Sequence[Provider]" = ()
        """Ordered sequence of additional `Provider` instances composed alongside local routes."""
        transforms: "Sequence[Transform]" = ()
        """Ordered sequence of reversible `Transform` instances applied across MCP list and call pipelines."""
    else:
        middleware: "Sequence[Any]" = ()
        """Ordered sequence of async JSON-RPC middleware wrapping `JSONRPCRouter.dispatch`."""
        telemetry: "Any | None" = None
        """Optional OpenTelemetry span configuration automatically wired via `TelemetryMiddleware` when enabled."""
        providers: "Sequence[Any]" = ()
        """Ordered sequence of additional `Provider` instances composed alongside local routes."""
        transforms: "Sequence[Any]" = ()
        """Ordered sequence of reversible `Transform` instances applied across MCP list and call pipelines."""

    def __post_init__(self) -> "None":
        validate_stream_cleanup_timeout(self.stream_cleanup_timeout)
        validate_log_level(self.default_log_level)
        if (
            isinstance(self.session_ttl_seconds, bool)
            or not math.isfinite(self.session_ttl_seconds)
            or self.session_ttl_seconds <= 0
        ):
            msg = f"session_ttl_seconds must be positive and finite, got {self.session_ttl_seconds}"
            raise ValueError(msg)
        if isinstance(self.list_page_size, bool) or self.list_page_size <= 0:
            msg = f"list_page_size must be a positive integer, got {self.list_page_size}"
            raise ValueError(msg)
        if self.max_blob_bytes is not None and (isinstance(self.max_blob_bytes, bool) or self.max_blob_bytes < 0):
            msg = f"max_blob_bytes must be non-negative or None, got {self.max_blob_bytes}"
            raise ValueError(msg)
        if isinstance(self.cache_ttl_ms, bool) or self.cache_ttl_ms < 0:
            msg = f"cache_ttl_ms must be non-negative, got {self.cache_ttl_ms}"
            raise ValueError(msg)
        if isinstance(self.subscription_max_streams, bool) or self.subscription_max_streams <= 0:
            msg = f"subscription_max_streams must be positive, got {self.subscription_max_streams}"
            raise ValueError(msg)
        if (
            isinstance(self.subscription_keepalive_seconds, bool)
            or not math.isfinite(self.subscription_keepalive_seconds)
            or self.subscription_keepalive_seconds <= 0
        ):
            msg = (
                f"subscription_keepalive_seconds must be positive and finite, got {self.subscription_keepalive_seconds}"
            )
            raise ValueError(msg)
        if isinstance(self.max_subscriptions_per_session, bool) or self.max_subscriptions_per_session <= 0:
            msg = f"max_subscriptions_per_session must be a positive integer, got {self.max_subscriptions_per_session}"
            raise ValueError(msg)
        if isinstance(self.stream_queue_capacity, bool) or self.stream_queue_capacity <= 0:
            msg = f"stream_queue_capacity must be positive, got {self.stream_queue_capacity}"
            raise ValueError(msg)
        _validate_optional_positive_int(self.max_tool_description_length, "max_tool_description_length")
        _validate_optional_positive_int(self.max_param_description_length, "max_param_description_length")
        _validate_optional_positive_int(self.max_output_field_description_length, "max_output_field_description_length")
        if self.allowed_hosts is not None:
            _validate_allowed_hosts(self.allowed_hosts)
        raw_oauth: object = self.oauth
        if raw_oauth is not None and not isinstance(raw_oauth, OAuthAuthConfig):
            msg = f"oauth must be an OAuthAuthConfig instance or None, got {type(raw_oauth).__name__}"
            raise TypeError(msg)
        self.middleware = _normalize_middleware(self.middleware)
        self.providers = _normalize_providers(self.providers)
        self.transforms = _normalize_transforms(self.transforms)
        self.completions = _normalize_completions(self.completions)
        _validate_telemetry(self.telemetry)
        if self.tasks is True:
            self.tasks = MCPTaskConfig()
        if self.a2ui is not None:
            normalize_a2ui_config(self.a2ui)
        self.ui_mime_types = _normalize_ui_mime_types(self.ui_mime_types)

    @property
    def a2ui_config(self) -> "A2UIConfig | None":
        """Return the normalized A2UI v1.0 configuration, or `None` when using auto-detection."""
        return normalize_a2ui_config(self.a2ui)

    @property
    def task_config(self) -> "MCPTaskConfig | None":
        """Return the normalized task configuration, if task support is enabled."""
        return normalize_task_config(self.tasks)


def _validate_allowed_hosts(value: "object") -> "None":
    """Validate that `allowed_hosts` is a sequence of non-empty host strings."""
    invalid_host_sequence = isinstance(value, (str, bytes)) or not isinstance(value, Sequence)
    if invalid_host_sequence:
        msg = "allowed_hosts must be a sequence of non-empty host strings"
        raise ValueError(msg)
    for item in cast("Sequence[object]", value):
        if not isinstance(item, str) or not item.strip():
            msg = f"allowed_hosts entries must be non-empty strings, got {item!r}"
            raise ValueError(msg)


def _normalize_ui_mime_types(value: "object") -> "tuple[str, ...] | None":
    if value is None:
        return None
    invalid_mime_sequence = isinstance(value, (str, bytes)) or not isinstance(value, Sequence)
    if invalid_mime_sequence:
        msg = "ui_mime_types must be a sequence of non-empty MIME type strings, not a single string or bytes"
        raise ValueError(msg)
    normalized: list[str] = []
    for item in cast("Sequence[object]", value):
        if not isinstance(item, str) or not item.strip():
            msg = f"ui_mime_types entries must be non-empty strings, got {item!r}"
            raise ValueError(msg)
        normalized.append(item.strip())
    return tuple(dict.fromkeys(normalized))


def _normalize_middleware(value: "object") -> "tuple[Any, ...]":
    """Validate that `middleware` is a sequence of callable JSON-RPC middleware objects."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        msg = "middleware must be a sequence of callable JSONRPCMiddleware instances, not a single string or bytes"
        raise TypeError(msg)
    normalized: list[Any] = []
    for item in cast("Sequence[object]", value):
        if not callable(item):
            msg = f"Every entry in middleware must be callable, got {type(item).__name__}"
            raise TypeError(msg)
        normalized.append(item)
    return tuple(normalized)


def _validate_telemetry(value: "object") -> "None":
    """Validate that `telemetry` is a `TelemetryConfig` instance or `None`."""
    if value is not None and not isinstance(value, TelemetryConfig):
        msg = f"telemetry must be a TelemetryConfig instance or None, got {type(value).__name__}"
        raise TypeError(msg)


def _normalize_providers(value: "object") -> "tuple[Provider, ...]":
    """Validate that `providers` is a sequence of `Provider` instances and normalize to a tuple."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        msg = "providers must be a sequence of Provider instances, not a single string or bytes"
        raise TypeError(msg)
    raw_items = cast("Sequence[object]", value)
    if not raw_items:
        return ()
    from litestar_mcp.mcp.providers import Provider

    validated: list[Provider] = []
    for item in raw_items:
        if not isinstance(item, Provider):
            msg = f"Every entry in providers must satisfy the Provider protocol, got {type(item).__name__}"
            raise TypeError(msg)
        validated.append(item)
    return tuple(validated)


def _normalize_transforms(value: "object") -> "tuple[Transform, ...]":
    """Validate that `transforms` is a sequence of `Transform` instances and normalize to a tuple."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        msg = "transforms must be a sequence of Transform instances, not a single string or bytes"
        raise TypeError(msg)
    raw_items = cast("Sequence[object]", value)
    if not raw_items:
        return ()
    from litestar_mcp.mcp.transforms import Transform

    validated: list[Transform] = []
    for item in raw_items:
        if not isinstance(item, Transform):
            msg = f"Every entry in transforms must satisfy the Transform protocol, got {type(item).__name__}"
            raise TypeError(msg)
        validated.append(item)
    return tuple(validated)


def _validate_optional_positive_int(value: "int | None", field_name: "str") -> "None":
    """Validate that an optional integer limit is positive when provided."""
    if value is None:
        return
    invalid_limit = isinstance(value, bool) or value <= 0
    if invalid_limit:
        msg = f"{field_name} must be positive or None, got {value}"
        raise ValueError(msg)


def _normalize_completions(value: "object") -> "tuple[Any, ...]":
    """Validate that `completions` is a sequence of callables or completion registrations."""
    invalid_sequence = isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence)
    if invalid_sequence:
        msg = "completions must be a sequence of completion callables or registrations, not a single string or bytes"
        raise ValueError(msg)
    normalized: list[Any] = []
    for item in cast("Sequence[object]", value):
        is_valid = callable(item) or callable(getattr(item, "handler", None))
        if not is_valid:
            msg = (
                "Every entry in completions must be callable or provide a callable handler attribute, "
                f"got {type(item).__name__}"
            )
            raise ValueError(msg)
        normalized.append(item)
    return tuple(normalized)

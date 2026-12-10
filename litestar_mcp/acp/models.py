"""Native msgspec wire models and error definitions for Agent Client Protocol (ACP)."""

from typing import Any, Literal

import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError

__all__ = (
    "ACP_AUTH_REQUIRED",
    "ACP_PROTOCOL_VERSION",
    "ACP_REQUEST_CANCELLED",
    "ACP_RESOURCE_NOT_FOUND",
    "ACP_UNSUPPORTED_PROTOCOL_VERSION",
    "ACPError",
    "AgentCapabilities",
    "AuthMethod",
    "AvailableCommand",
    "ClientCapabilities",
    "ContentBlock",
    "FileSystemCapabilities",
    "ImplementationInfo",
    "InitializeParams",
    "InitializeResult",
    "MCPCapabilities",
    "MCPServerSpec",
    "PermissionOption",
    "PlanEntry",
    "PromptCapabilities",
    "RequestPermissionOutcome",
    "RequestPermissionParams",
    "RequestPermissionResult",
    "SessionCancelParams",
    "SessionCloseParams",
    "SessionConfigOption",
    "SessionForkParams",
    "SessionInfo",
    "SessionListParams",
    "SessionListResult",
    "SessionLoadParams",
    "SessionMode",
    "SessionModeState",
    "SessionNewParams",
    "SessionNewResult",
    "SessionPromptParams",
    "SessionPromptResult",
    "SessionResumeParams",
    "SessionSetConfigOptionParams",
    "SessionSetModeParams",
    "SessionUpdateNotification",
    "StopReason",
)

ACP_PROTOCOL_VERSION: int = 1
"""Current supported Agent Client Protocol integer revision."""

ACP_AUTH_REQUIRED: int = -32000
"""ACP JSON-RPC error code indicating authentication is required."""

ACP_RESOURCE_NOT_FOUND: int = -32002
"""ACP JSON-RPC error code indicating a session or resource was not found."""

ACP_UNSUPPORTED_PROTOCOL_VERSION: int = -32022
"""ACP JSON-RPC error code indicating an unsupported protocolVersion."""

ACP_REQUEST_CANCELLED: int = -32800
"""ACP JSON-RPC error code indicating the request was cancelled."""

StopReason = Literal["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"]
"""Terminal reason why an ACP `session/prompt` turn concluded."""


class ACPError(LitestarMCPError):
    """Structured Agent Client Protocol JSON-RPC 2.0 error."""

    code: int
    """JSON-RPC 2.0 or ACP integer error code."""
    message: str
    """Human-readable error description."""
    data: Any | None
    """Optional structured error metadata."""

    def __init__(self, code: int, message: str, data: Any | None = None) -> None:
        """Initialize an ACP JSON-RPC error.

        Args:
            code: JSON-RPC 2.0 or ACP integer error code.
            message: Human-readable error description.
            data: Optional structured error metadata.
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        """Serialize the error into a JSON-RPC 2.0 error object dictionary."""
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            payload["data"] = self.data
        return payload


class ImplementationInfo(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Client or agent implementation metadata exchanged during `initialize`."""

    name: str
    """Programmatic implementation identifier."""
    version: str
    """Implementation version string."""
    title: str | None = None
    """Optional human-readable display title."""


class FileSystemCapabilities(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Client filesystem callback capabilities advertised during `initialize`."""

    read_text_file: bool = False
    """Whether the client supports `fs/read_text_file` callbacks."""
    write_text_file: bool = False
    """Whether the client supports `fs/write_text_file` callbacks."""


class ClientCapabilities(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Client capabilities advertised during the ACP `initialize` handshake."""

    fs: FileSystemCapabilities | None = None
    """Optional filesystem callback capability flags."""
    terminal: bool = False
    """Whether the client supports `terminal/*` callbacks."""


class MCPCapabilities(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Agent MCP server transport capabilities advertised during `initialize`."""

    http: bool = False
    """Whether the agent accepts client-supplied HTTP MCP servers."""
    sse: bool = False
    """Whether the agent accepts client-supplied SSE MCP servers."""


class PromptCapabilities(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Agent prompt content capabilities advertised during `initialize`."""

    image: bool = False
    """Whether the agent accepts image content blocks."""
    audio: bool = False
    """Whether the agent accepts audio content blocks."""
    embedded_context: bool = False
    """Whether the agent accepts embedded resource context blocks."""


class AgentCapabilities(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Agent capabilities advertised in the ACP `initialize` response."""

    load_session: bool = False
    """Whether the agent supports `session/load`."""
    mcp_capabilities: MCPCapabilities = msgspec.field(default_factory=MCPCapabilities)
    """Supported transport types for client-supplied MCP servers."""
    prompt_capabilities: PromptCapabilities = msgspec.field(default_factory=PromptCapabilities)
    """Supported prompt content block capabilities."""
    session_capabilities: dict[str, Any] = msgspec.field(default_factory=dict)
    """Supported session management capabilities (`list`, `resume`, `fork`, `close`)."""


class AuthMethod(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Authentication method advertised by the agent during `initialize`."""

    id: str
    """Unique identifier for the authentication method."""
    name: str
    """Human-readable authentication method name."""
    description: str | None = None
    """Optional explanation of how to authenticate with this method."""


class InitializeParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `initialize` request."""

    protocol_version: int
    """Requested ACP integer protocol version."""
    client_capabilities: ClientCapabilities = msgspec.field(default_factory=ClientCapabilities)
    """Capabilities supported by the connecting client."""
    client_info: ImplementationInfo | None = None
    """Optional client implementation metadata."""


class InitializeResult(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Result payload for the ACP `initialize` response."""

    protocol_version: int
    """Negotiated ACP integer protocol version."""
    agent_capabilities: AgentCapabilities = msgspec.field(default_factory=AgentCapabilities)
    """Capabilities supported by the agent server."""
    agent_info: ImplementationInfo | None = None
    """Optional agent implementation metadata."""
    auth_methods: list[AuthMethod] = msgspec.field(default_factory=list)
    """Supported authentication methods advertised by the agent."""


class MCPServerSpec(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Client-supplied MCP server specification in `session/new` or `session/load`."""

    name: str
    """Logical name identifying the MCP server."""
    type: Literal["stdio", "http", "sse"] = "stdio"
    """Transport type for connecting to the MCP server (defaults to `stdio` per ACP v1 untagged stdio schema)."""
    url: str | None = None
    """Endpoint URL for `http` or `sse` MCP servers."""
    command: str | None = None
    """Executable command for `stdio` MCP servers."""
    args: list[str] = msgspec.field(default_factory=list)
    """Optional command arguments for `stdio` MCP servers."""
    headers: list[dict[str, str]] | dict[str, str] = msgspec.field(default_factory=list)
    """Optional HTTP headers for `http` or `sse` MCP servers (`HttpHeader` list or mapping)."""
    env: list[dict[str, str]] | dict[str, str] = msgspec.field(default_factory=list)
    """Optional environment variables for `stdio` MCP servers (`EnvVariable` list or mapping)."""


class SessionMode(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Selectable operating mode or specialist exposed for an ACP session."""

    id: str
    """Unique mode identifier."""
    name: str
    """Human-readable mode name."""
    description: str | None = None
    """Optional description of the mode."""


class SessionModeState(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Current mode selection and available modes for an ACP session."""

    current_mode_id: str
    """Identifier of the currently active mode."""
    available_modes: list[SessionMode]
    """List of modes selectable in this session."""


class SessionConfigOption(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Configurable session option advertised to ACP clients."""

    id: str
    """Unique configuration option identifier."""
    name: str
    """Human-readable option label."""
    current_value: str
    """Currently selected option value."""
    options: list[dict[str, str]] = msgspec.field(default_factory=list)
    """Allowed option choices as key/value descriptor mappings."""
    description: str | None = None
    """Optional description of what this option controls."""
    category: str | None = None
    """Optional UI grouping category for this option."""


class SessionNewParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/new` request."""

    cwd: str = ""
    """Workspace working directory associated with the new session."""
    mcp_servers: list[MCPServerSpec] = msgspec.field(default_factory=list)
    """Optional client-supplied MCP server specifications."""


class SessionNewResult(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Result payload for the ACP `session/new` response."""

    session_id: str
    """Unique identifier of the newly created session."""
    modes: SessionModeState | None = None
    """Optional mode state available for the session."""
    config_options: list[SessionConfigOption] = msgspec.field(default_factory=list)
    """Optional session configuration options."""


class SessionLoadParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/load` request."""

    session_id: str
    """Identifier of the session to load."""
    cwd: str = ""
    """Workspace working directory for the loaded session."""
    mcp_servers: list[MCPServerSpec] = msgspec.field(default_factory=list)
    """Optional client-supplied MCP server specifications."""


class SessionResumeParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/resume` request."""

    session_id: str
    """Identifier of the session to resume."""
    cwd: str = ""
    """Workspace working directory for the resumed session."""
    mcp_servers: list[MCPServerSpec] = msgspec.field(default_factory=list)
    """Optional client-supplied MCP server specifications."""


class SessionListParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/list` request."""

    cwd: str | None = None
    """Optional workspace directory filter."""
    cursor: str | None = None
    """Optional opaque pagination cursor."""


class SessionInfo(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Summary metadata describing a persisted ACP session."""

    session_id: str
    """Unique session identifier."""
    cwd: str = ""
    """Workspace working directory associated with the session."""
    title: str | None = None
    """Optional human-readable session title."""
    updated_at: str | None = None
    """Optional ISO-8601 timestamp of the latest session update."""


class SessionListResult(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Result payload for the ACP `session/list` response."""

    sessions: list[SessionInfo]
    """Page of sessions visible to the caller."""
    next_cursor: str | None = None
    """Optional pagination cursor for retrieving the next page."""


class SessionForkParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/fork` request."""

    session_id: str
    """Identifier of the source session to fork."""
    cwd: str = ""
    """Workspace working directory for the forked session."""
    mcp_servers: list[MCPServerSpec] = msgspec.field(default_factory=list)
    """Optional client-supplied MCP server specifications."""


class SessionCloseParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/close` request."""

    session_id: str
    """Identifier of the session to close."""


class SessionSetModeParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/set_mode` request."""

    session_id: str
    """Identifier of the target session."""
    mode_id: str
    """Identifier of the mode to activate."""


class SessionSetConfigOptionParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/set_config_option` request."""

    session_id: str
    """Identifier of the target session."""
    config_id: str
    """Identifier of the configuration option to update."""
    value: str
    """New value to assign to the configuration option."""


class ContentBlock(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Typed content block carried in ACP prompts and streamed message chunks."""

    type: Literal["text", "image", "audio", "resource", "resource_link"]
    """Content block discriminator."""
    text: str | None = None
    """Text payload for `text` content blocks."""
    data: str | None = None
    """Base64-encoded binary payload for `image` or `audio` blocks."""
    mime_type: str | None = None
    """MIME type for binary or resource content blocks."""
    uri: str | None = None
    """Resource URI for `resource` or `resource_link` blocks."""
    name: str | None = None
    """Optional display name for `resource_link` blocks."""
    resource: dict[str, Any] | None = None
    """Optional nested `EmbeddedResource` payload for `resource` content blocks."""


class SessionPromptParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/prompt` request."""

    session_id: str
    """Identifier of the session receiving the prompt."""
    prompt: list[ContentBlock]
    """Ordered content blocks composing the user prompt."""


class SessionPromptResult(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Result payload for the ACP `session/prompt` response."""

    stop_reason: StopReason
    """Reason the prompt turn ended."""


class SessionCancelParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/cancel` notification."""

    session_id: str
    """Identifier of the session whose active turn should be cancelled."""


class PlanEntry(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Single task entry within an ACP `plan` session update."""

    content: str
    """Description of the planned step."""
    status: Literal["pending", "in_progress", "completed"]
    """Execution status of the planned step."""
    priority: Literal["high", "medium", "low"]
    """Relative priority of the planned step."""


class AvailableCommand(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Slash command advertised in an ACP `available_commands_update` notification."""

    name: str
    """Slash command name without a leading slash."""
    description: str = ""
    """Human-readable description of the command."""
    input: dict[str, Any] | None = None
    """Optional input hint schema for command arguments."""


class PermissionOption(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Selectable decision option presented in `session/request_permission`."""

    option_id: str
    """Unique identifier returned when the user selects this option."""
    name: str
    """Human-readable label for the permission option."""
    kind: Literal["allow_once", "allow_always", "reject_once", "reject_always"]
    """Permission disposition semantics for this option."""


class RequestPermissionParams(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the agent-to-client `session/request_permission` request."""

    session_id: str
    """Identifier of the session requesting tool permission."""
    tool_call: dict[str, Any]
    """Tool call metadata payload describing the action needing approval."""
    options: list[PermissionOption]
    """Permission choices offered to the client."""


class RequestPermissionOutcome(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Outcome payload returned inside `RequestPermissionResult`."""

    outcome: Literal["selected", "cancelled"]
    """Whether the user selected an option or cancelled the request."""
    option_id: str | None = None
    """Selected option identifier when `outcome` is `"selected"`."""


class RequestPermissionResult(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Result payload for the `session/request_permission` callback."""

    outcome: RequestPermissionOutcome
    """Structured permission decision outcome."""


class SessionUpdateNotification(msgspec.Struct, kw_only=True, omit_defaults=True, rename="camel"):
    """Parameters for the ACP `session/update` notification."""

    session_id: str
    """Identifier of the session emitting the update."""
    update: dict[str, Any]
    """Structured ACP session update event payload."""

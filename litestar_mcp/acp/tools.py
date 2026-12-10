"""ACP client tool synthesis, MCP server policy validation, slash commands, and permission bridge."""

import inspect
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import msgspec

from litestar_mcp.acp.models import (
    ACPError,
    AvailableCommand,
    ClientCapabilities,
    MCPServerSpec,
    PermissionOption,
    RequestPermissionParams,
    RequestPermissionResult,
)
from litestar_mcp.agent.spec import TRANSFER_TOOL_NAME
from litestar_mcp.core.jsonrpc import INVALID_PARAMS
from litestar_mcp.core.tools import Tool, ToolCall
from litestar_mcp.mcp.registry import PromptRegistration

if TYPE_CHECKING:
    from litestar_mcp.acp.config import ACPMCPServerPolicy
    from litestar_mcp.acp.connection import ACPPeer
    from litestar_mcp.agent.runtime import ToolApprovalDecision, ToolApprovalHandler
    from litestar_mcp.mcp.skills import SkillCatalog

__all__ = (
    "build_approval_handler",
    "build_available_commands",
    "synthesize_client_tools",
    "validate_mcp_servers",
)

_ALLOWED_HTTP_SCHEMES = frozenset({"http", "https"})


def validate_mcp_servers(
    servers: "Sequence[MCPServerSpec]",
    policy: "ACPMCPServerPolicy",
) -> "None":
    """Validate client-supplied `mcpServers` against a fail-closed `ACPMCPServerPolicy`.

    Args:
        servers: Sequence of client-supplied MCP server specifications.
        policy: Security policy controlling allowed transports and HTTP/SSE hostnames.

    Raises:
        ACPError: With `INVALID_PARAMS` when any server violates the policy or has an invalid URL.
    """
    if not servers:
        return

    allowed_hosts = frozenset(host.strip().lower() for host in policy.allowed_hosts if host.strip())

    for spec in servers:
        if spec.type == "stdio":
            if not policy.allow_stdio:
                raise ACPError(INVALID_PARAMS, "Client-supplied stdio MCP servers are disabled by policy")
            continue

        if spec.type in ("http", "sse"):
            if not policy.allow_http:
                raise ACPError(
                    INVALID_PARAMS,
                    f"Client-supplied {spec.type} MCP servers are disabled by policy",
                )
            if not spec.url or not isinstance(spec.url, str):
                raise ACPError(
                    INVALID_PARAMS,
                    f"MCP server '{spec.name}' must provide a valid HTTP or HTTPS URL",
                )
            parsed = urlsplit(spec.url)
            hostname = parsed.hostname.lower() if parsed.hostname else ""
            if parsed.scheme.lower() not in _ALLOWED_HTTP_SCHEMES or not hostname:
                raise ACPError(
                    INVALID_PARAMS,
                    f"MCP server '{spec.name}' must use an http or https URL with a valid host",
                )
            if not allowed_hosts or hostname not in allowed_hosts:
                raise ACPError(
                    INVALID_PARAMS,
                    f"MCP server host '{hostname}' is not allowed by policy",
                )
            continue

        raise ACPError(INVALID_PARAMS, f"Unsupported MCP server transport type: {spec.type!r}")


def _synthesize_fs_tools(
    connection: "ACPPeer",
    session_id: "str",
    capabilities: "ClientCapabilities",
) -> "list[Tool]":
    """Synthesize client filesystem `fs/*` callback tools."""
    tools: list[Tool] = []
    if capabilities.fs is None:
        return tools

    if capabilities.fs.read_text_file:

        async def acp_fs_read_text_file(
            path: str,
            line: int | None = None,
            limit: int | None = None,
        ) -> Any:
            """Read a text file from the ACP client workspace."""
            payload: dict[str, Any] = {"sessionId": session_id, "path": path}
            if line is not None:
                payload["line"] = line
            if limit is not None:
                payload["limit"] = limit
            return await connection.send_request("fs/read_text_file", payload)

        tools.append(
            Tool(
                acp_fs_read_text_file,
                name="acp_fs_read_text_file",
                description="Read a text file from the ACP client workspace.",
                read_only=True,
            )
        )

    if capabilities.fs.write_text_file:

        async def acp_fs_write_text_file(path: str, content: str) -> Any:
            """Write text content to a file in the ACP client workspace."""
            return await connection.send_request(
                "fs/write_text_file",
                {"sessionId": session_id, "path": path, "content": content},
            )

        tools.append(
            Tool(
                acp_fs_write_text_file,
                name="acp_fs_write_text_file",
                description="Write text content to a file in the ACP client workspace.",
                annotations={"destructiveHint": True},
            )
        )

    return tools


def _synthesize_terminal_tools(connection: "ACPPeer", session_id: "str") -> "list[Tool]":
    """Synthesize client terminal `terminal/*` callback tools."""

    async def acp_terminal_create(
        command: str,
        args: list[str] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        output_byte_limit: int | None = None,
    ) -> Any:
        """Create and start a command in an ACP client terminal."""
        payload: dict[str, Any] = {"sessionId": session_id, "command": command}
        if args is not None:
            payload["args"] = args
        if cwd is not None:
            payload["cwd"] = cwd
        if env is not None:
            payload["env"] = env
        if output_byte_limit is not None:
            payload["outputByteLimit"] = output_byte_limit
        return await connection.send_request("terminal/create", payload)

    async def acp_terminal_output(terminal_id: str) -> Any:
        """Read buffered output from an ACP client terminal."""
        return await connection.send_request(
            "terminal/output",
            {"sessionId": session_id, "terminalId": terminal_id},
        )

    async def acp_terminal_wait_for_exit(terminal_id: str) -> Any:
        """Wait for an ACP client terminal process to exit."""
        return await connection.send_request(
            "terminal/wait_for_exit",
            {"sessionId": session_id, "terminalId": terminal_id},
        )

    async def acp_terminal_kill(terminal_id: str) -> Any:
        """Terminate a running process inside an ACP client terminal."""
        return await connection.send_request(
            "terminal/kill",
            {"sessionId": session_id, "terminalId": terminal_id},
        )

    async def acp_terminal_release(terminal_id: str) -> Any:
        """Release an ACP client terminal and free its resources."""
        return await connection.send_request(
            "terminal/release",
            {"sessionId": session_id, "terminalId": terminal_id},
        )

    return [
        Tool(
            acp_terminal_create,
            name="acp_terminal_create",
            description="Create and start a command in an ACP client terminal.",
            annotations={"destructiveHint": True},
        ),
        Tool(
            acp_terminal_output,
            name="acp_terminal_output",
            description="Read buffered output from an ACP client terminal.",
            read_only=True,
        ),
        Tool(
            acp_terminal_wait_for_exit,
            name="acp_terminal_wait_for_exit",
            description="Wait for an ACP client terminal process to exit.",
            read_only=True,
        ),
        Tool(
            acp_terminal_kill,
            name="acp_terminal_kill",
            description="Terminate a running process inside an ACP client terminal.",
            annotations={"destructiveHint": True},
        ),
        Tool(
            acp_terminal_release,
            name="acp_terminal_release",
            description="Release an ACP client terminal and free its resources.",
        ),
    ]


def synthesize_client_tools(
    connection: "ACPPeer",
    session_id: "str",
    capabilities: "ClientCapabilities",
) -> "tuple[Tool, ...]":
    """Synthesize per-session `Tool` wrappers for advertised ACP client `fs/*` and `terminal/*` capabilities.

    Args:
        connection: Outbound ACP peer used to dispatch client callback RPCs.
        session_id: Active ACP session identifier included in every outbound RPC payload.
        capabilities: Client capabilities advertised during the ACP `initialize` handshake.

    Returns:
        Tuple of synthesized `Tool` instances, or an empty tuple when no callbacks are advertised.
    """
    tools = _synthesize_fs_tools(connection, session_id, capabilities)
    if capabilities.terminal:
        tools.extend(_synthesize_terminal_tools(connection, session_id))
    return tuple(tools)


def _format_prompt_input_hint(arguments: "Any") -> "dict[str, Any] | None":
    """Format MCP prompt argument descriptors into an ACP `AvailableCommand` input hint."""
    if not arguments or not isinstance(arguments, Sequence) or isinstance(arguments, (str, bytes)):
        return None
    parts: list[str] = []
    for arg in arguments:
        if isinstance(arg, Mapping):
            arg_name = str(arg.get("name") or "").strip()
            required = bool(arg.get("required", False))
        else:
            arg_name = str(getattr(arg, "name", None) or "").strip()
            required = bool(getattr(arg, "required", False))
        if arg_name:
            parts.append(f"<{arg_name}>" if required else f"[{arg_name}]")
    if not parts:
        return None
    return {"hint": " ".join(parts)}


async def build_available_commands(
    skill_catalog: "SkillCatalog | None" = None,
    prompts: "Mapping[str, Any] | None" = None,
    *,
    request: "Any | None" = None,
) -> "list[AvailableCommand]":
    """Project discovered skills and registered MCP prompts into sorted ACP slash commands.

    Args:
        skill_catalog: Optional `SkillCatalog` providing discoverable skills.
        prompts: Optional mapping of registered MCP prompt descriptors or `PromptRegistration` objects.
        request: Optional Litestar request forwarded to `SkillCatalog.list_skills` for tenant filtering.

    Returns:
        Sorted, deduplicated list of `AvailableCommand` structs.
    """
    commands_by_name: dict[str, AvailableCommand] = {}

    if skill_catalog is not None:
        raw_skills = skill_catalog.list_skills(request) if request is not None else skill_catalog.list_skills()
        skills = await raw_skills if inspect.isawaitable(raw_skills) else raw_skills
        for skill in skills:
            cleaned_name = skill.name.strip().lstrip("/")
            if not cleaned_name:
                continue
            commands_by_name[cleaned_name] = AvailableCommand(
                name=cleaned_name,
                description=skill.description or "",
            )

    if prompts is not None:
        for key, entry in prompts.items():
            if isinstance(entry, PromptRegistration):
                raw_name = entry.name or key
                description = entry.description or ""
                arguments: Any = entry.get_arguments()
            elif isinstance(entry, Mapping):
                raw_name = entry.get("name") or key
                description = str(entry.get("description") or "")
                arguments = entry.get("arguments")
            else:
                raw_name = key
                description = ""
                arguments = None
            cleaned_name = str(raw_name).strip().lstrip("/")
            if not cleaned_name:
                continue
            commands_by_name[cleaned_name] = AvailableCommand(
                name=cleaned_name,
                description=description,
                input=_format_prompt_input_hint(arguments),
            )

    return [commands_by_name[name] for name in sorted(commands_by_name)]


def _build_permission_options(*, allow_persistent_approvals: "bool") -> "list[PermissionOption]":
    """Build the ACP `PermissionOption` choices according to the persistence policy."""
    if allow_persistent_approvals:
        return [
            PermissionOption(option_id="allow_once", name="Allow once", kind="allow_once"),
            PermissionOption(option_id="allow_always", name="Allow always", kind="allow_always"),
            PermissionOption(option_id="reject_once", name="Reject once", kind="reject_once"),
            PermissionOption(option_id="reject_always", name="Reject always", kind="reject_always"),
        ]
    return [
        PermissionOption(option_id="allow_once", name="Allow once", kind="allow_once"),
        PermissionOption(option_id="reject_once", name="Reject once", kind="reject_once"),
    ]


def _resolve_permission_decision(
    result: "RequestPermissionResult",
    options_by_id: "Mapping[str, str]",
    cached_decisions: "dict[str, Literal['approve', 'reject']]",
    tool_name: "str",
    *,
    allow_persistent_approvals: "bool",
) -> "ToolApprovalDecision":
    """Map a decoded `RequestPermissionResult` to a `ToolApprovalDecision` and update persistent cache."""
    if result.outcome.outcome == "cancelled":
        return "cancel"

    selected_kind = options_by_id.get(result.outcome.option_id or "")
    if selected_kind == "allow_once":
        return "approve"
    if selected_kind == "allow_always":
        if allow_persistent_approvals:
            cached_decisions[tool_name] = "approve"
        return "approve"
    if selected_kind == "reject_always" and allow_persistent_approvals:
        cached_decisions[tool_name] = "reject"
    return "reject"


def build_approval_handler(
    connection: "ACPPeer",
    session_id: "str",
    *,
    allow_persistent_approvals: "bool" = False,
    persistent_decisions: "dict[str, Literal['approve', 'reject']] | None" = None,
) -> "ToolApprovalHandler":
    """Create a `ToolApprovalHandler` bridging tool execution checks to `session/request_permission`.

    Args:
        connection: Outbound ACP peer used to send `session/request_permission` requests.
        session_id: Active ACP session identifier.
        allow_persistent_approvals: When `True`, advertise `allow_always` and `reject_always`
            options and cache persistent decisions per tool name for the session.
        persistent_decisions: Optional per-session mapping storing cached `allow_always`
            and `reject_always` decisions across turns when `allow_persistent_approvals` is enabled.

    Returns:
        An async `ToolApprovalHandler` returning `"approve"`, `"reject"`, or `"cancel"`.
    """
    cached_decisions: dict[str, Literal["approve", "reject"]] = (
        persistent_decisions if persistent_decisions is not None else {}
    )
    options = _build_permission_options(allow_persistent_approvals=allow_persistent_approvals)
    options_by_id = {option.option_id: option.kind for option in options}

    async def _approval_handler(tool: "Tool", call: "ToolCall") -> "ToolApprovalDecision":
        if tool.name == TRANSFER_TOOL_NAME or tool.annotations.get("readOnlyHint") is True:
            return "approve"

        if allow_persistent_approvals and tool.name in cached_decisions:
            return cached_decisions[tool.name]

        params = RequestPermissionParams(
            session_id=session_id,
            tool_call={
                "toolCallId": call.call_id,
                "title": tool.title or tool.name,
                "name": tool.name,
                "rawInput": dict(call.arguments),
            },
            options=options,
        )

        try:
            raw_result = await connection.send_request(
                "session/request_permission",
                msgspec.to_builtins(params),
            )
            result = (
                raw_result
                if isinstance(raw_result, RequestPermissionResult)
                else msgspec.convert(raw_result, RequestPermissionResult)
            )
        except (ACPError, TimeoutError, RuntimeError, msgspec.ValidationError, TypeError):
            return "reject"

        return _resolve_permission_decision(
            result,
            options_by_id,
            cached_decisions,
            tool.name,
            allow_persistent_approvals=allow_persistent_approvals,
        )

    return _approval_handler

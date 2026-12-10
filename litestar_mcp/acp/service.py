"""Transport-agnostic Agent Client Protocol (ACP) protocolVersion 1 server engine."""

import functools
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import anyio
import msgspec

from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.models import (
    ACP_PROTOCOL_VERSION,
    ACP_REQUEST_CANCELLED,
    ACP_RESOURCE_NOT_FOUND,
    ACP_UNSUPPORTED_PROTOCOL_VERSION,
    ACPError,
    AgentCapabilities,
    AuthMethod,
    ClientCapabilities,
    ContentBlock,
    ImplementationInfo,
    InitializeParams,
    InitializeResult,
    MCPCapabilities,
    SessionCancelParams,
    SessionCloseParams,
    SessionConfigOption,
    SessionForkParams,
    SessionListParams,
    SessionListResult,
    SessionLoadParams,
    SessionMode,
    SessionModeState,
    SessionNewParams,
    SessionNewResult,
    SessionPromptParams,
    SessionPromptResult,
    SessionResumeParams,
    SessionSetConfigOptionParams,
    SessionSetModeParams,
    SessionUpdateNotification,
    StopReason,
)
from litestar_mcp.acp.sessions import ACPSessionIndex, ACPSessionMetadata, _delete_session_history
from litestar_mcp.acp.tools import (
    build_approval_handler,
    build_available_commands,
    synthesize_client_tools,
    validate_mcp_servers,
)
from litestar_mcp.agent.guards import BudgetExceededError
from litestar_mcp.agent.runtime import TurnCancelledError, TurnRequest
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.agent.streaming import AgentStreamFrame
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from litestar_mcp.acp.connection import ACPPeer
    from litestar_mcp.agent.runtime import AgentRuntime
    from litestar_mcp.mcp.registry import PromptRegistration
    from litestar_mcp.mcp.skills import SkillCatalog

__all__ = (
    "ACPConnectionState",
    "ACPService",
)

_T = TypeVar("_T")
_logger = logging.getLogger(__name__)
_REPLAY_UPDATE_KINDS = {"user": "user_message_chunk", "assistant": "agent_message_chunk"}
_TEXT_FRAME_UPDATE_KINDS = {"delta": "agent_message_chunk", "thought": "agent_thought_chunk"}


class _OwnerToolContext(ToolContext):
    """ToolContext preserving an explicit ACP connection owner alongside request or stdio fields."""

    __slots__ = ("_explicit_owner",)

    def __init__(
        self,
        owner: "str",
        *,
        session_id: "str | None" = None,
        base: "ToolContext | None" = None,
    ) -> "None":
        if base is not None:
            super().__init__(
                user=base.user,
                auth=base.auth,
                tenant_id=base.tenant_id,
                roles=base.roles,
                scopes=base.scopes,
                session_id=session_id if session_id is not None else base.session_id,
                turn_id=base.turn_id,
                request=base.request,
                state=dict(base.state),
                type_encoders=base.type_encoders,
                container=base.container,
                dishka_container=base.dishka_container,
                dependency_resolver=base.dependency_resolver,
            )
        else:
            super().__init__(session_id=session_id)
        self._explicit_owner = owner

    def owner_key(self) -> "str":
        """Return the explicit ACP connection owner identifier."""
        return self._explicit_owner


@dataclass(slots=True)
class ACPConnectionState:
    """Per-connection negotiated ACP state and active turn cancellation registry."""

    owner: "str" = ANONYMOUS_OWNER
    """Owner identifier scoping session visibility for this connection."""
    context: "ToolContext | None" = None
    """Optional request-scoped tool execution and principal context."""
    initialized: "bool" = False
    """Whether the ACP `initialize` handshake has completed for this connection."""
    protocol_version: "int" = ACP_PROTOCOL_VERSION
    """Negotiated ACP integer protocol version."""
    client_capabilities: "ClientCapabilities" = field(default_factory=ClientCapabilities)
    """Capabilities advertised by the client during `initialize`."""
    active_cancels: "dict[str, anyio.Event]" = field(default_factory=dict)
    """Active prompt cancellation events keyed by `session_id`."""
    persistent_approvals: "dict[str, dict[str, Literal['approve', 'reject']]]" = field(default_factory=dict)
    """Per-session cached tool approval decisions when `allow_persistent_approvals` is enabled."""
    prompt_locks: "dict[str, anyio.Lock]" = field(default_factory=dict)
    """Per-session locks serializing overlapping `session/prompt` calls on the same session."""
    closed: "bool" = False
    """Whether the transport for this connection has closed; queued prompts stop instead of starting."""

    def cancel_all(self) -> "None":
        """Signal cooperative cancellation on every active prompt for this connection."""
        for event in tuple(self.active_cancels.values()):
            event.set()

    def close(self) -> "None":
        """Mark the connection closed and cancel every active prompt."""
        self.closed = True
        self.cancel_all()

    def prompt_lock(self, session_id: "str") -> "anyio.Lock":
        """Return the serialization lock for `session_id`, creating it on demand."""
        return self.prompt_locks.setdefault(session_id, anyio.Lock())


class ACPService:
    """Transport-agnostic Agent Client Protocol (protocolVersion 1) server engine."""

    __slots__ = (
        "_auth_methods",
        "_config",
        "_config_options",
        "_config_options_by_id",
        "_prompts",
        "_runtime",
        "_session_index",
        "_skill_catalog",
    )

    def __init__(
        self,
        runtime: "AgentRuntime",
        *,
        config: "ACPConfig | None" = None,
        session_index: "ACPSessionIndex | None" = None,
        skill_catalog: "SkillCatalog | None" = None,
        prompts: "Mapping[str, PromptRegistration | Mapping[str, Any]] | None" = None,
        config_options: "Sequence[SessionConfigOption] | None" = None,
        auth_methods: "Sequence[AuthMethod] | None" = None,
    ) -> "None":
        """Initialize the ACP server protocol engine.

        Args:
            runtime: `AgentRuntime` executing agent turns and persisting conversation history.
            config: Optional `ACPConfig` controlling server metadata, MCP server policy, and approvals.
            session_index: Optional `ACPSessionIndex` storing owner-scoped session metadata.
            skill_catalog: Optional `SkillCatalog` projected into ACP slash commands.
            prompts: Optional mapping of registered MCP prompts projected into ACP slash commands.
            config_options: Optional sequence of configurable `SessionConfigOption` entries.
            auth_methods: Optional sequence of `AuthMethod` descriptors advertised during `initialize`.
        """
        self._runtime = runtime
        self._config = config if config is not None else ACPConfig()
        self._session_index = (
            session_index
            if session_index is not None
            else ACPSessionIndex(
                ttl_seconds=self._config.session_ttl_seconds,
                on_evict=functools.partial(_delete_session_history, runtime.sessions),
            )
        )
        self._skill_catalog = skill_catalog
        self._prompts = prompts
        self._config_options: tuple[SessionConfigOption, ...] = tuple(config_options) if config_options else ()
        self._config_options_by_id: dict[str, SessionConfigOption] = {opt.id: opt for opt in self._config_options}
        self._auth_methods: tuple[AuthMethod, ...] = tuple(auth_methods) if auth_methods else ()

    @property
    def config(self) -> "ACPConfig":
        """Active `ACPConfig` governing this service."""
        return self._config

    @property
    def session_index(self) -> "ACPSessionIndex":
        """Owner-isolated `ACPSessionIndex` backing session lifecycle operations."""
        return self._session_index

    async def handle_request(
        self,
        method: "str",
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        *,
        context: "ToolContext | None" = None,
    ) -> "Any":
        """Dispatch an inbound ACP JSON-RPC 2.0 request and return the result payload.

        Args:
            method: ACP JSON-RPC method name.
            params: Decoded JSON-RPC parameters dictionary.
            connection: Outbound `ACPPeer` used for notifications and client callbacks.
            state: Per-connection mutable `ACPConnectionState`.
            context: Optional per-request `ToolContext` overriding `state.context` without
                mutating shared connection state across concurrent requests.

        Returns:
            Result payload suitable for JSON-RPC serialization.

        Raises:
            ACPError: If the method is unknown, parameters are invalid, the connection is
                not initialized, or the requested resource is not found.
        """
        if method == "initialize":
            return self._handle_initialize(params, state)

        self._require_initialized(state)

        if method == "authenticate":
            return self._handle_authenticate(params)

        handlers = {
            "session/new": self._handle_session_new,
            "session/load": self._handle_session_load,
            "session/resume": self._handle_session_resume,
            "session/list": self._handle_session_list,
            "session/fork": self._handle_session_fork,
            "session/close": self._handle_session_close,
            "session/set_mode": self._handle_session_set_mode,
            "session/set_config_option": self._handle_session_set_config_option,
            "session/prompt": self._handle_session_prompt,
        }
        handler = handlers.get(method)
        if handler is None:
            raise ACPError(METHOD_NOT_FOUND, f"Unknown ACP method: {method}")
        return await handler(params, connection, state, context)

    async def handle_notification(
        self,
        method: "str",
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
    ) -> "None":
        """Dispatch an inbound ACP JSON-RPC 2.0 notification.

        Args:
            method: ACP JSON-RPC notification method name.
            params: Decoded JSON-RPC parameters dictionary.
            connection: Outbound `ACPPeer` for the active connection.
            state: Per-connection mutable `ACPConnectionState`.
        """
        del connection
        if method == "session/cancel":
            try:
                req = msgspec.convert(params, SessionCancelParams)
            except (msgspec.ValidationError, TypeError):
                return
            cancel_event = state.active_cancels.get(req.session_id)
            if cancel_event is not None:
                cancel_event.set()

    @staticmethod
    def _decode_params(params: "dict[str, Any]", target_type: "type[_T]") -> "_T":
        try:
            return msgspec.convert(params, target_type)
        except (msgspec.ValidationError, TypeError) as exc:
            raise ACPError(INVALID_PARAMS, f"Invalid ACP parameters: {exc}") from exc

    @staticmethod
    def _extract_prompt_text(blocks: "Sequence[ContentBlock]") -> "str":
        parts: list[str] = []
        for block in blocks:
            if block.type == "text" and block.text:
                parts.append(block.text)
            elif block.type == "resource":
                embedded_text = block.resource.get("text") if isinstance(block.resource, dict) else None
                if isinstance(embedded_text, str) and embedded_text:
                    parts.append(embedded_text)
                elif block.text:
                    parts.append(block.text)
            elif block.type == "resource_link" and block.uri:
                label = block.name or block.uri
                parts.append(f"[{label}]({block.uri})")
        return "\n".join(parts)

    @staticmethod
    def _allowed_option_values(option: "SessionConfigOption") -> "set[str]":
        values: set[str] = set()
        for entry in option.options:
            raw = entry.get("value")
            if raw is None:
                raw = entry.get("id")
            if isinstance(raw, str):
                values.add(raw)
        return values

    @staticmethod
    def _resolve_stop_reason(producer_error: "list[Exception]", cancel_event: "anyio.Event") -> "StopReason":
        """Map a finished turn to an ACP stop reason, re-raising unexpected producer errors."""
        if producer_error:
            err = producer_error[0]
            if isinstance(err, TurnCancelledError):
                return "cancelled"
            if isinstance(err, BudgetExceededError):
                return "max_turn_requests"
            raise err
        return "cancelled" if cancel_event.is_set() else "end_turn"

    def _require_initialized(self, state: "ACPConnectionState") -> "None":
        if not state.initialized:
            raise ACPError(INVALID_REQUEST, "ACP connection not initialized")

    def _resolve_owner(self, state: "ACPConnectionState", context: "ToolContext | None" = None) -> "str":
        effective_ctx = context if context is not None else state.context
        if effective_ctx is not None:
            ctx_owner = effective_ctx.owner_key()
            if ctx_owner is not None:
                return ctx_owner
        return state.owner or ANONYMOUS_OWNER

    def _resolve_turn_context(
        self,
        state: "ACPConnectionState",
        owner: "str",
        session_id: "str",
        context: "ToolContext | None" = None,
    ) -> "ToolContext | None":
        effective_ctx = context if context is not None else state.context
        if owner != ANONYMOUS_OWNER and (effective_ctx is None or effective_ctx.owner_key() != owner):
            return _OwnerToolContext(owner, session_id=session_id, base=effective_ctx)
        return effective_ctx

    async def _ensure_anonymous_session_seeded(self, owner: "str", session_id: "str") -> "None":
        """Re-seed an empty history record if an anonymous ACP session's history TTL lapsed."""
        if owner != ANONYMOUS_OWNER:
            return
        async with self._runtime.sessions.lock(owner, session_id):
            if await self._runtime.sessions.load(owner, session_id) is None:
                await self._runtime.sessions.save(owner, session_id, [])

    def _available_agents(self) -> "list[Agent]":
        target = self._runtime.target
        if isinstance(target, AgentGroup):
            return [target.coordinator, *target.specialists.values()]
        return [target]

    def _default_mode_id(self) -> "str":
        target = self._runtime.target
        if isinstance(target, AgentGroup):
            return target.coordinator.name
        return target.name

    def _resolve_mode_id(self, mode_id: "str | None") -> "str":
        """Return `mode_id` when it names a current agent, otherwise the default mode."""
        if mode_id is not None and any(agent.name == mode_id for agent in self._available_agents()):
            return mode_id
        return self._default_mode_id()

    def _build_mode_state(self, current_mode_id: "str | None") -> "SessionModeState":
        modes = [
            SessionMode(
                id=agent.name,
                name=agent.name,
                description=agent.description or None,
            )
            for agent in self._available_agents()
        ]
        return SessionModeState(current_mode_id=self._resolve_mode_id(current_mode_id), available_modes=modes)

    def _build_config_options(self, config_values: "Mapping[str, str]") -> "list[SessionConfigOption]":
        return [
            msgspec.structs.replace(opt, current_value=config_values.get(opt.id, opt.current_value))
            for opt in self._config_options
        ]

    async def _send_update(self, connection: "ACPPeer", session_id: "str", update: "dict[str, Any]") -> "None":
        notification = SessionUpdateNotification(session_id=session_id, update=update)
        await connection.send_notification("session/update", msgspec.to_builtins(notification))

    async def _emit_available_commands(
        self,
        connection: "ACPPeer",
        session_id: "str",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "None":
        effective_ctx = context if context is not None else state.context
        request = effective_ctx.request if effective_ctx is not None else None
        commands = await build_available_commands(self._skill_catalog, self._prompts, request=request)
        if not commands:
            return
        await self._send_update(
            connection,
            session_id,
            {
                "sessionUpdate": "available_commands_update",
                "availableCommands": msgspec.to_builtins(commands),
            },
        )

    def _handle_initialize(self, params: "dict[str, Any]", state: "ACPConnectionState") -> "InitializeResult":
        req = self._decode_params(params, InitializeParams)
        if isinstance(req.protocol_version, bool) or req.protocol_version < 1:
            raise ACPError(
                ACP_UNSUPPORTED_PROTOCOL_VERSION,
                f"Unsupported ACP protocolVersion: {req.protocol_version}",
            )

        negotiated = min(req.protocol_version, ACP_PROTOCOL_VERSION)
        state.protocol_version = negotiated
        state.client_capabilities = req.client_capabilities
        state.initialized = True

        return InitializeResult(
            protocol_version=negotiated,
            agent_capabilities=AgentCapabilities(
                load_session=True,
                mcp_capabilities=MCPCapabilities(http=False, sse=False),
                session_capabilities={"list": {}, "resume": {}, "fork": {}, "close": {}},
            ),
            agent_info=ImplementationInfo(name=self._config.name, version=self._config.version),
            auth_methods=list(self._auth_methods),
        )

    def _handle_authenticate(self, params: "dict[str, Any]") -> "dict[str, Any]":
        """Acknowledge an advertised `methodId`; transport authentication runs via Litestar guards/auth."""
        method_id = params.get("methodId")
        if not isinstance(method_id, str) or not method_id:
            raise ACPError(INVALID_PARAMS, "authenticate requires a non-empty string 'methodId'")
        valid_ids = {method.id for method in self._auth_methods}
        if method_id not in valid_ids:
            raise ACPError(INVALID_PARAMS, f"Unknown authentication method: {method_id}")
        return {}

    async def _handle_session_new(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionNewResult":
        req = self._decode_params(params, SessionNewParams)
        validate_mcp_servers(req.mcp_servers, self._config.mcp_server_policy)

        owner = self._resolve_owner(state, context)
        default_mode = self._default_mode_id()
        default_config = {opt.id: opt.current_value for opt in self._config_options}

        meta = await self._session_index.create(
            owner,
            cwd=req.cwd,
            mode_id=default_mode,
            config_values=default_config,
        )
        async with self._runtime.sessions.lock(owner, meta.session_id):
            await self._runtime.sessions.save(owner, meta.session_id, [])

        await self._emit_available_commands(connection, meta.session_id, state, context)

        return SessionNewResult(
            session_id=meta.session_id,
            modes=self._build_mode_state(meta.mode_id),
            config_options=self._build_config_options(meta.config_values),
        )

    async def _handle_session_load(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionNewResult":
        req = self._decode_params(params, SessionLoadParams)
        validate_mcp_servers(req.mcp_servers, self._config.mcp_server_policy)

        owner = self._resolve_owner(state, context)
        meta = await self._session_index.get(owner, req.session_id)
        if meta is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")

        if req.cwd and req.cwd != meta.cwd:
            meta = await self._session_index.update(msgspec.structs.replace(meta, cwd=req.cwd))

        async with self._runtime.sessions.lock(owner, meta.session_id):
            history = await self._runtime.sessions.load(owner, meta.session_id) or []

        for message in history:
            update_kind = _REPLAY_UPDATE_KINDS.get(message.role)
            if update_kind is not None and message.content:
                await self._send_update(
                    connection,
                    meta.session_id,
                    {
                        "sessionUpdate": update_kind,
                        "content": {"type": "text", "text": message.content},
                    },
                )

        await self._emit_available_commands(connection, meta.session_id, state, context)

        return SessionNewResult(
            session_id=meta.session_id,
            modes=self._build_mode_state(meta.mode_id),
            config_options=self._build_config_options(meta.config_values),
        )

    async def _handle_session_resume(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionNewResult":
        del connection
        req = self._decode_params(params, SessionResumeParams)
        validate_mcp_servers(req.mcp_servers, self._config.mcp_server_policy)
        owner = self._resolve_owner(state, context)
        meta = await self._session_index.get(owner, req.session_id)
        if meta is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")

        if req.cwd and req.cwd != meta.cwd:
            meta = await self._session_index.update(msgspec.structs.replace(meta, cwd=req.cwd))

        return SessionNewResult(
            session_id=meta.session_id,
            modes=self._build_mode_state(meta.mode_id),
            config_options=self._build_config_options(meta.config_values),
        )

    async def _handle_session_list(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionListResult":
        del connection
        req = self._decode_params(params, SessionListParams)
        owner = self._resolve_owner(state, context)
        try:
            items, next_cursor = await self._session_index.list_sessions(
                owner,
                cwd=req.cwd,
                cursor=req.cursor,
            )
        except ValueError as exc:
            raise ACPError(INVALID_PARAMS, str(exc)) from exc
        return SessionListResult(
            sessions=[item.to_session_info() for item in items],
            next_cursor=next_cursor,
        )

    async def _handle_session_fork(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionNewResult":
        del connection
        req = self._decode_params(params, SessionForkParams)
        validate_mcp_servers(req.mcp_servers, self._config.mcp_server_policy)
        owner = self._resolve_owner(state, context)
        forked = await self._session_index.fork(
            owner,
            req.session_id,
            self._runtime.sessions,
            cwd=req.cwd or None,
        )
        return SessionNewResult(
            session_id=forked.session_id,
            modes=self._build_mode_state(forked.mode_id),
            config_options=self._build_config_options(forked.config_values),
        )

    async def _handle_session_close(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "dict[str, Any]":
        del connection
        req = self._decode_params(params, SessionCloseParams)
        owner = self._resolve_owner(state, context)
        cancel_event = state.active_cancels.get(req.session_id)
        if cancel_event is not None:
            cancel_event.set()
        state.persistent_approvals.pop(req.session_id, None)
        state.prompt_locks.pop(req.session_id, None)
        deleted = await self._session_index.delete(owner, req.session_id)
        if not deleted:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")
        await _delete_session_history(self._runtime.sessions, owner, req.session_id)
        return {}

    async def _handle_session_set_mode(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "dict[str, Any]":
        req = self._decode_params(params, SessionSetModeParams)
        owner = self._resolve_owner(state, context)
        meta = await self._session_index.get(owner, req.session_id)
        if meta is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")

        valid_modes = {agent.name for agent in self._available_agents()}
        if req.mode_id not in valid_modes:
            raise ACPError(INVALID_PARAMS, f"Unknown mode: {req.mode_id}")

        await self._session_index.update(msgspec.structs.replace(meta, mode_id=req.mode_id))
        await self._send_update(
            connection,
            req.session_id,
            {
                "sessionUpdate": "current_mode_update",
                "currentModeId": req.mode_id,
            },
        )
        return {}

    async def _handle_session_set_config_option(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "dict[str, Any]":
        req = self._decode_params(params, SessionSetConfigOptionParams)
        owner = self._resolve_owner(state, context)
        meta = await self._session_index.get(owner, req.session_id)
        if meta is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")

        option = self._config_options_by_id.get(req.config_id)
        if option is None:
            raise ACPError(INVALID_PARAMS, f"Unknown config option: {req.config_id}")

        allowed_values = self._allowed_option_values(option)
        if allowed_values and req.value not in allowed_values:
            raise ACPError(INVALID_PARAMS, f"Invalid value {req.value!r} for config option {req.config_id!r}")

        updated_values = dict(meta.config_values)
        updated_values[req.config_id] = req.value
        updated_meta = await self._session_index.update(msgspec.structs.replace(meta, config_values=updated_values))
        updated_options = self._build_config_options(updated_meta.config_values)
        serialized_options = msgspec.to_builtins(updated_options)
        await self._send_update(
            connection,
            req.session_id,
            {
                "sessionUpdate": "config_option_update",
                "configOptions": serialized_options,
            },
        )
        return {"configOptions": serialized_options}

    async def _translate_and_emit_frame(
        self,
        frame: "AgentStreamFrame",
        connection: "ACPPeer",
        meta: "ACPSessionMetadata",
    ) -> "ACPSessionMetadata":
        text_update_kind = _TEXT_FRAME_UPDATE_KINDS.get(frame.event_type)
        if text_update_kind is not None and frame.text:
            await self._send_update(
                connection,
                meta.session_id,
                {
                    "sessionUpdate": text_update_kind,
                    "content": {"type": "text", "text": frame.text},
                },
            )
            return meta

        if frame.event_type == "tool_call":
            await self._send_update(
                connection,
                meta.session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": frame.call_id or "",
                    "title": frame.tool_name or "",
                    "status": "in_progress",
                    "rawInput": frame.payload if frame.payload is not None else {},
                },
            )
            return meta

        if frame.event_type == "tool_result":
            payload = frame.payload or {}
            is_error = bool(payload.get("is_error", False))
            await self._send_update(
                connection,
                meta.session_id,
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": frame.call_id or str(payload.get("call_id") or ""),
                    "status": "failed" if is_error else "completed",
                    "rawOutput": payload.get("content"),
                },
            )
            return meta

        if frame.event_type == "agent_transfer" and frame.agent_name:
            updated_meta = await self._session_index.update_if_exists(
                msgspec.structs.replace(meta, mode_id=frame.agent_name)
            )
            effective_meta = (
                updated_meta if updated_meta is not None else msgspec.structs.replace(meta, mode_id=frame.agent_name)
            )
            await self._send_update(
                connection,
                effective_meta.session_id,
                {
                    "sessionUpdate": "current_mode_update",
                    "currentModeId": frame.agent_name,
                },
            )
            return effective_meta

        return meta

    async def _handle_session_prompt(
        self,
        params: "dict[str, Any]",
        connection: "ACPPeer",
        state: "ACPConnectionState",
        context: "ToolContext | None" = None,
    ) -> "SessionPromptResult":
        req = self._decode_params(params, SessionPromptParams)
        owner = self._resolve_owner(state, context)
        user_message = self._extract_prompt_text(req.prompt)

        if await self._session_index.get(owner, req.session_id) is None:
            raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")

        async with state.prompt_lock(req.session_id):
            if state.closed:
                raise ACPError(ACP_REQUEST_CANCELLED, "ACP connection closed")
            meta = await self._session_index.get(owner, req.session_id)
            if meta is None:
                raise ACPError(ACP_RESOURCE_NOT_FOUND, f"Session not found: {req.session_id}")
            await self._ensure_anonymous_session_seeded(owner, req.session_id)

            client_tools = synthesize_client_tools(connection, req.session_id, state.client_capabilities)
            persistent_decisions = (
                state.persistent_approvals.setdefault(req.session_id, {})
                if self._config.allow_persistent_approvals
                else None
            )
            approval_handler = build_approval_handler(
                connection,
                req.session_id,
                allow_persistent_approvals=self._config.allow_persistent_approvals,
                persistent_decisions=persistent_decisions,
            )
            cancel_event = anyio.Event()
            state.active_cancels[req.session_id] = cancel_event

            turn = TurnRequest(
                user_message=user_message,
                session_id=req.session_id,
                context=self._resolve_turn_context(state, owner, req.session_id, context),
                extra_tools=client_tools,
                agent_name=self._resolve_mode_id(meta.mode_id),
                approval_handler=approval_handler,
                cancel_event=cancel_event,
            )

            producer_error: list[Exception] = []
            send, receive = anyio.create_memory_object_stream[AgentStreamFrame](self._runtime.stream_buffer)

            async def _run_producer() -> "None":
                async with send:
                    try:
                        await self._runtime.produce(turn, send)
                    except (TurnCancelledError, BudgetExceededError, ACPError) as exc:
                        producer_error.append(exc)
                    except Exception as exc:
                        _logger.exception("Unhandled error in ACP session/prompt for session %s", req.session_id)
                        wrapped = ACPError(INTERNAL_ERROR, "Internal agent error")
                        wrapped.__cause__ = exc
                        producer_error.append(wrapped)

            try:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_run_producer)
                    async with receive:
                        async for frame in receive:
                            meta = await self._translate_and_emit_frame(frame, connection, meta)
            finally:
                if state.active_cancels.get(req.session_id) is cancel_event:
                    state.active_cancels.pop(req.session_id, None)

            stop_reason = self._resolve_stop_reason(producer_error, cancel_event)
            await self._session_index.update_if_exists(meta)
            return SessionPromptResult(stop_reason=stop_reason)

"""Protocol bridges connecting Litestar agents, ACP, MCP tools, and A2A."""

import inspect
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import uuid4

import anyio

from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.sessions import ANONYMOUS_OWNER
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.tools import Tool

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from a2a.server.agent_execution import AgentExecutor
    from litestar.types import Guard

    from litestar_mcp.a2a import LitestarA2A
    from litestar_mcp.acp.client import ACPClient, SessionUpdateHandler
    from litestar_mcp.agent.sessions import SessionStore
    from litestar_mcp.agent.spec import Agent, AgentGroup
    from litestar_mcp.core.observability import TelemetryConfig

__all__ = (
    "acp_to_a2a",
    "acp_to_tools",
    "agent_to_acp",
)

_DEFAULT_MAX_CACHED_SESSIONS = 1024


def _extract_message_chunk_text(update: Mapping[str, Any]) -> str | None:
    """Extract text from an ACP `agent_message_chunk` session update payload."""
    if update.get("sessionUpdate") != "agent_message_chunk":
        return None
    content = update.get("content")
    if isinstance(content, Mapping):
        if content.get("type") == "text":
            text = content.get("text")
            if isinstance(text, str):
                return text
        return None
    if isinstance(content, str):
        return content
    return None


def agent_to_acp(
    agent_or_group: "Agent | AgentGroup",
    path: str = "/acp",
    *,
    runtime: "AgentRuntime | None" = None,
    config: ACPConfig | None = None,
    sessions: "SessionStore | None" = None,
    allowed_hosts: tuple[str, ...] = (),
    allowed_origins: tuple[str, ...] = (),
    guards: "Sequence[Guard]" = (),
    auth: Any | None = None,
    route_opt: dict[str, Any] | None = None,
) -> LitestarACP:
    """Mount an `Agent` or `AgentGroup` as a `LitestarACP` plugin.

    Args:
        agent_or_group: Single `Agent` or multi-agent `AgentGroup` to expose over ACP.
        path: Mount path of the ACP WebSocket endpoint (defaults to `"/acp"`).
        runtime: Optional pre-built `AgentRuntime`. Defaults to
            `AgentRuntime(target=agent_or_group, sessions=sessions)`.
        config: Optional explicit `ACPConfig`. When `None`, constructed from the
            remaining keyword parameters.
        sessions: Optional `SessionStore` used when creating the default `AgentRuntime`.
        allowed_hosts: Optional allowlist of `Host` header values accepted for WebSocket handshakes.
        allowed_origins: Optional allowlist of exact `Origin` header values accepted for WebSocket handshakes.
        guards: Litestar guards applied to the ACP route.
        auth: Optional authentication policy merged into `opt["auth"]` on the ACP route.
        route_opt: Extra Litestar `opt` entries merged onto the ACP route.

    Returns:
        Configured `LitestarACP` plugin instance.

    Raises:
        ValueError: If `config` is passed alongside config-builder keyword overrides, or
            `runtime` is passed alongside `sessions`.
    """
    if runtime is not None and sessions is not None:
        msg = "Cannot pass both 'runtime' and 'sessions' to agent_to_acp"
        raise ValueError(msg)
    if config is not None and (
        path != "/acp" or allowed_hosts or allowed_origins or guards or auth is not None or route_opt is not None
    ):
        msg = "Cannot pass 'config' alongside path, host, origin, guard, auth, or route_opt overrides"
        raise ValueError(msg)
    effective_runtime = runtime if runtime is not None else AgentRuntime(target=agent_or_group, sessions=sessions)
    effective_config = (
        config
        if config is not None
        else ACPConfig(
            path=path,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            guards=guards,
            auth=auth,
            route_opt=dict(route_opt or {}),
        )
    )
    return LitestarACP(effective_runtime, config=effective_config)


def acp_to_tools(
    client: "ACPClient",
    *,
    session_id: str | None = None,
    cwd: str = ".",
    name: str = "acp_prompt",
    description: str = "Send a prompt to a remote ACP agent and return its response.",
    on_update: "SessionUpdateHandler | None" = None,
) -> list[Tool]:
    """Wrap an `ACPClient` as a callable `Tool` suitable for Litestar agents and MCP servers.

    Args:
        client: Connected `ACPClient` instance used to execute prompts.
        session_id: Optional ACP session identifier used for every caller.
            When omitted, one session per calling owner is created with
            `client.new_session(cwd)` on first use and reused for that owner's
            later calls, so conversation history is not shared between owners.
            A call that passes its own `session_id` argument uses that session.
        cwd: Workspace working directory passed to `client.new_session` when lazily
            creating a session.
        name: Logical tool name exposed to models (defaults to `"acp_prompt"`).
        description: Human-readable description advertised in the tool schema.
        on_update: Optional sync or async callback also invoked for each streamed
            `session/update` payload during `client.prompt`.

    Returns:
        Single-element list containing the constructed `Tool`.
    """
    pinned_session_id = session_id
    pool = _ACPSessionPool(client, cwd)

    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Prompt text to send to the ACP agent.",
            },
            "session_id": {
                "type": "string",
                "description": "Optional ACP session identifier.",
            },
        },
        "required": ["prompt"],
    }

    async def _invoke_acp_prompt(
        prompt: str,
        session_id: str | None = None,
        *,
        _tool_context: ToolContext | None = None,
    ) -> dict[str, Any]:
        active_session_id = session_id or pinned_session_id
        if not active_session_id:
            owner = (_tool_context.owner_key() if _tool_context is not None else None) or ANONYMOUS_OWNER
            active_session_id = await pool.get_or_create(owner, "")

        chunks: list[str] = []

        async def _collect_update(update: dict[str, Any]) -> None:
            text = _extract_message_chunk_text(update)
            if text is not None:
                chunks.append(text)
            if on_update is not None:
                res = on_update(update)
                if inspect.isawaitable(res):
                    await res

        async with pool.prompt_lock(active_session_id):
            result = await client.prompt(active_session_id, prompt, on_update=_collect_update)
        return {
            "session_id": active_session_id,
            "stop_reason": result.get("stopReason"),
            "text": "".join(chunks),
        }

    return [
        Tool.from_schema(
            name=name,
            description=description,
            parameters=parameters,
            call=_invoke_acp_prompt,
        )
    ]


async def _create_acp_session(client: "ACPClient", cwd: str) -> str:
    """Create a remote ACP session and validate the returned `sessionId`."""
    created = await client.new_session(cwd)
    raw_sid = created.get("sessionId")
    if not isinstance(raw_sid, str) or not raw_sid:
        msg = "ACP new_session response did not include a valid 'sessionId'"
        raise RuntimeError(msg)
    return raw_sid


def _resolve_a2a_endpoint(path: str, base_url: str) -> tuple[str, str]:
    """Resolve `(route_path, interface_url)` from a relative or absolute A2A path."""
    if path.startswith(("http://", "https://")):
        return urlparse(path).path or "/a2a", path
    route_path = path if path.startswith("/") else f"/{path}"
    return route_path, f"{base_url.rstrip('/')}{route_path}"


def _resolve_context_owner(
    call_context: Any,
    owner_resolver: "Callable[[Any], str]",
) -> str:
    """Resolve an owner key from an A2A `ServerCallContext`, defaulting to `ANONYMOUS_OWNER`."""
    if call_context is None:
        return ANONYMOUS_OWNER
    resolved = owner_resolver(call_context)
    return resolved or ANONYMOUS_OWNER


class _ACPSessionPool:
    """Owner-scoped LRU cache of remote ACP sessions and per-session prompt locks."""

    __slots__ = (
        "_active_by_task",
        "_cancelled_tasks",
        "_client",
        "_cwd",
        "_key_locks",
        "_lock",
        "_max_sessions",
        "_prompt_locks",
        "_sessions",
    )

    def __init__(self, client: "ACPClient", cwd: str) -> None:
        self._client = client
        self._cwd = cwd
        self._max_sessions = _DEFAULT_MAX_CACHED_SESSIONS
        self._sessions: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._active_by_task: dict[tuple[str, str], str] = {}
        self._cancelled_tasks: set[tuple[str, str]] = set()
        self._key_locks: dict[tuple[str, str], anyio.Lock] = {}
        self._prompt_locks: dict[str, anyio.Lock] = {}
        self._lock = anyio.Lock()

    async def get_or_create(self, owner: str, context_key: str) -> str:
        """Return an existing ACP session ID for `(owner, context_key)` or create a new one."""
        key = (owner, context_key)
        async with self._lock:
            existing = self._sessions.get(key)
            if existing is not None:
                self._sessions.move_to_end(key)
                return existing
            key_lock = self._key_locks.setdefault(key, anyio.Lock())

        async with key_lock:
            async with self._lock:
                existing = self._sessions.get(key)
                if existing is not None:
                    self._sessions.move_to_end(key)
                    return existing
            raw_sid = await _create_acp_session(self._client, self._cwd)
            async with self._lock:
                self._sessions[key] = raw_sid
                self._sessions.move_to_end(key)
                while len(self._sessions) > self._max_sessions:
                    evicted_key, evicted_sid = self._sessions.popitem(last=False)
                    self._key_locks.pop(evicted_key, None)
                    prompt_lock = self._prompt_locks.get(evicted_sid)
                    if prompt_lock is not None and not prompt_lock.locked():
                        self._prompt_locks.pop(evicted_sid, None)
            return raw_sid

    def prompt_lock(self, acp_session_id: str) -> anyio.Lock:
        """Return the prompt serialization lock for `acp_session_id`."""
        return self._prompt_locks.setdefault(acp_session_id, anyio.Lock())

    def bind_task(self, owner: str, task_key: str, acp_session_id: str) -> None:
        """Record an active `(owner, task_key)` to `acp_session_id` mapping."""
        if task_key:
            self._active_by_task[(owner, task_key)] = acp_session_id

    def unbind_task(self, owner: str, task_key: str) -> None:
        """Remove an active `(owner, task_key)` mapping once execution completes."""
        if task_key:
            self._active_by_task.pop((owner, task_key), None)

    def mark_cancelled(self, owner: str, task_key: str) -> None:
        """Record that A2A `cancel` already emitted a cancelled terminal event for `(owner, task_key)`."""
        if task_key:
            self._cancelled_tasks.add((owner, task_key))

    def consume_cancelled(self, owner: str, task_key: str) -> bool:
        """Return and clear whether A2A `cancel` already emitted a cancelled event for `(owner, task_key)`."""
        if not task_key:
            return False
        key = (owner, task_key)
        if key in self._cancelled_tasks:
            self._cancelled_tasks.discard(key)
            return True
        return False

    def lookup_for_cancel(self, owner: str, task_key: str) -> str | None:
        """Resolve an active owner-scoped ACP session ID for `cancel` by task ID."""
        if not task_key:
            return None
        return self._active_by_task.get((owner, task_key))


def _build_acp_a2a_executor(
    client: "ACPClient",
    cwd: str,
    *,
    owner_resolver: "Callable[[Any], str]",
) -> "AgentExecutor":
    """Create an `AgentExecutor` subclass bridging owner-isolated A2A contexts onto an `ACPClient`."""
    from a2a.server.agent_execution import AgentExecutor, RequestContext
    from a2a.server.events import EventQueue
    from a2a.types import (
        Artifact,
        Part,
        Task,
        TaskArtifactUpdateEvent,
        TaskState,
        TaskStatus,
        TaskStatusUpdateEvent,
    )

    pool = _ACPSessionPool(client, cwd)

    async def _emit_artifact(
        event_queue: EventQueue,
        task_key: str,
        context_id: str,
        text: str,
        *,
        append: bool,
        last_chunk: bool,
    ) -> None:
        await event_queue.enqueue_event(
            TaskArtifactUpdateEvent(
                task_id=task_key,
                context_id=context_id,
                artifact=Artifact(artifact_id="response", parts=[Part(text=text)]),
                append=append,
                last_chunk=last_chunk,
            )
        )

    async def _emit_status(event_queue: EventQueue, task_key: str, context_id: str, state: TaskState) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(task_id=task_key, context_id=context_id, status=TaskStatus(state=state))
        )

    class _ACPBridgeAgentExecutor(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            task_key = context.task_id or ""
            context_id = context.context_id or ""
            owner = _resolve_context_owner(context.call_context, owner_resolver)
            if context.current_task is None:
                await event_queue.enqueue_event(
                    Task(
                        id=task_key,
                        context_id=context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                        history=[context.message] if context.message is not None else [],
                    )
                )

            acp_session_id = await pool.get_or_create(owner, context_id or task_key or uuid4().hex)
            pool.bind_task(owner, task_key, acp_session_id)
            chunk_count = 0

            async def _on_acp_update(update: dict[str, Any]) -> None:
                nonlocal chunk_count
                text = _extract_message_chunk_text(update)
                if not text:
                    return
                await _emit_artifact(event_queue, task_key, context_id, text, append=chunk_count > 0, last_chunk=False)
                chunk_count += 1

            already_cancelled = False
            try:
                async with pool.prompt_lock(acp_session_id):
                    prompt_result = await client.prompt(
                        acp_session_id,
                        context.get_user_input(),
                        on_update=_on_acp_update,
                    )
            finally:
                pool.unbind_task(owner, task_key)
                already_cancelled = pool.consume_cancelled(owner, task_key)

            if prompt_result.get("stopReason") == "cancelled":
                if not already_cancelled:
                    await _emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_CANCELED)
                return

            await _emit_artifact(event_queue, task_key, context_id, "", append=chunk_count > 0, last_chunk=True)
            await _emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_COMPLETED)

        async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
            task_key = context.task_id or ""
            context_id = context.context_id or ""
            owner = _resolve_context_owner(context.call_context, owner_resolver)
            acp_session_id = pool.lookup_for_cancel(owner, task_key)
            if acp_session_id is not None:
                pool.mark_cancelled(owner, task_key)
                await client.cancel(acp_session_id)
            await _emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_CANCELED)

    return _ACPBridgeAgentExecutor()


def acp_to_a2a(
    client: "ACPClient",
    *,
    name: str,
    description: str,
    base_url: str,
    path: str = "/a2a",
    cwd: str = ".",
    task_store: Any | None = None,
    owner_resolver: "Callable[[Any], str] | None" = None,
    context_builder: Any | None = None,
    auth: Any | None = None,
    route_opt: dict[str, Any] | None = None,
    enable_http_json: bool = True,
    telemetry: "TelemetryConfig | None" = None,
) -> "LitestarA2A":
    """Expose a remote `ACPClient` as an A2A 1.0 `LitestarA2A` plugin.

    Lazily imports `a2a-sdk` inside the function body so importing
    `litestar_mcp.agent.bridges.acp` never requires the optional `a2a` extra.

    Args:
        client: Connected `ACPClient` instance backing incoming A2A requests.
        name: Agent name advertised in the A2A `AgentCard`.
        description: Human-readable agent description advertised in the `AgentCard`.
        base_url: Base URL used to construct the advertised `AgentInterface` when
            `path` is relative.
        path: Route path or absolute URL for the A2A JSON-RPC endpoint.
        cwd: Workspace working directory passed to `client.new_session` per A2A context.
        task_store: Optional A2A `TaskStore` override. Defaults to an owner-scoped
            `InMemoryTaskStore`.
        owner_resolver: Optional callable resolving owner string from `ServerCallContext`.
        context_builder: Optional `(request, context)` callback forwarded to `A2AConfig`.
        auth: Optional authentication policy merged into `opt["auth"]` on A2A routes.
        route_opt: Optional route `opt` mapping applied to A2A transport routes.
        enable_http_json: Whether to mount and advertise the A2A 1.0 HTTP+JSON transport.
        telemetry: Optional OpenTelemetry tracing for incoming A2A requests.

    Returns:
        Configured `LitestarA2A` plugin instance.

    Raises:
        MissingDependencyError: If `a2a-sdk` (`litestar-mcp[a2a]`) is not installed.
    """
    try:
        from a2a.server.request_handlers import DefaultRequestHandler
        from a2a.server.tasks import InMemoryTaskStore
        from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
    except ImportError as exc:
        raise MissingDependencyError(package="a2a-sdk", extra="a2a") from exc

    from litestar_mcp.a2a import A2AConfig, LitestarA2A, build_a2a_plugins
    from litestar_mcp.agent.bridges.a2a import _default_owner_resolver

    effective_resolver = owner_resolver or _default_owner_resolver
    effective_task_store = task_store or InMemoryTaskStore(owner_resolver=effective_resolver)
    route_path, interface_url = _resolve_a2a_endpoint(path, base_url)

    supported_interfaces = [
        AgentInterface(
            url=interface_url,
            protocol_binding="JSONRPC",
            protocol_version="1.0",
        )
    ]
    if enable_http_json:
        supported_interfaces.append(
            AgentInterface(
                url=interface_url,
                protocol_binding="HTTP+JSON",
                protocol_version="1.0",
            )
        )

    card = AgentCard(
        name=name,
        description=description,
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id=name, name=name, description=description, tags=["acp"])],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=supported_interfaces,
    )

    request_handler = DefaultRequestHandler(
        agent_executor=_build_acp_a2a_executor(client, cwd, owner_resolver=effective_resolver),
        task_store=effective_task_store,
        agent_card=card,
        plugins=build_a2a_plugins(telemetry),
    )
    config = A2AConfig(
        path=route_path,
        auth=auth,
        context_builder=context_builder,
        route_opt=dict(route_opt) if route_opt is not None else {},
        enable_http_json=enable_http_json,
    )
    return LitestarA2A(
        agent_card=card,
        request_handler=request_handler,
        config=config,
    )

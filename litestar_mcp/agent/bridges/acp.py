"""Protocol bridges connecting Litestar agents, ACP, MCP tools, and A2A."""

import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import uuid4

import anyio

from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.tools import Tool

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from litestar.types import Guard

    from litestar_mcp.a2a import LitestarA2A
    from litestar_mcp.acp.client import ACPClient, SessionUpdateHandler
    from litestar_mcp.agent.sessions import SessionStore
    from litestar_mcp.agent.spec import Agent, AgentGroup

__all__ = (
    "acp_to_a2a",
    "acp_to_tools",
    "agent_to_acp",
)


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
    """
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
        session_id: Optional default ACP session identifier reused across calls.
            When omitted, a session is lazily created via `client.new_session(cwd)`
            on first invocation and reused for subsequent calls without an explicit
            `session_id` argument.
        cwd: Workspace working directory passed to `client.new_session` when lazily
            creating a session.
        name: Logical tool name exposed to models (defaults to `"acp_prompt"`).
        description: Human-readable description advertised in the tool schema.
        on_update: Optional sync or async callback also invoked for each streamed
            `session/update` payload during `client.prompt`.

    Returns:
        Single-element list containing the constructed `Tool`.
    """
    default_session_id: str | None = session_id
    session_lock = anyio.Lock()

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

    async def _invoke_acp_prompt(prompt: str, session_id: str | None = None) -> dict[str, Any]:
        nonlocal default_session_id
        active_session_id = session_id or default_session_id
        if not active_session_id:
            async with session_lock:
                if not default_session_id:
                    created = await client.new_session(cwd)
                    raw_sid = created.get("sessionId")
                    if not isinstance(raw_sid, str) or not raw_sid:
                        msg = "ACP new_session response did not include a valid 'sessionId'"
                        raise RuntimeError(msg)
                    default_session_id = raw_sid
                active_session_id = default_session_id

        chunks: list[str] = []

        async def _collect_update(update: dict[str, Any]) -> None:
            text = _extract_message_chunk_text(update)
            if text is not None:
                chunks.append(text)
            if on_update is not None:
                res = on_update(update)
                if inspect.isawaitable(res):
                    await res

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


def _resolve_a2a_endpoint(path: str, base_url: str) -> tuple[str, str]:
    """Resolve `(route_path, interface_url)` from a relative or absolute A2A path."""
    if path.startswith(("http://", "https://")):
        return urlparse(path).path or "/a2a", path
    route_path = path if path.startswith("/") else f"/{path}"
    return route_path, f"{base_url.rstrip('/')}{route_path}"


def _build_acp_a2a_executor(client: "ACPClient", cwd: str) -> Any:
    """Create an `AgentExecutor` subclass bridging A2A contexts onto an `ACPClient`."""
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

    class _ACPBridgeAgentExecutor(AgentExecutor):
        def __init__(self) -> None:
            self._sessions_by_context: dict[str, str] = {}
            self._active_sessions_by_task: dict[str, str] = {}
            self._session_lock = anyio.Lock()

        async def _get_or_create_session(self, context_key: str) -> str:
            existing = self._sessions_by_context.get(context_key)
            if existing is not None:
                return existing
            async with self._session_lock:
                existing = self._sessions_by_context.get(context_key)
                if existing is not None:
                    return existing
                created = await client.new_session(cwd)
                raw_sid = created.get("sessionId")
                if not isinstance(raw_sid, str) or not raw_sid:
                    msg = "ACP new_session response did not include a valid 'sessionId'"
                    raise RuntimeError(msg)
                self._sessions_by_context[context_key] = raw_sid
                return raw_sid

        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            task_key = context.task_id or ""
            context_id = context.context_id or ""
            if context.current_task is None:
                await event_queue.enqueue_event(
                    Task(
                        id=task_key,
                        context_id=context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                        history=[context.message] if context.message is not None else [],
                    )
                )

            context_key = context_id or task_key or uuid4().hex
            acp_session_id = await self._get_or_create_session(context_key)
            if task_key:
                self._active_sessions_by_task[task_key] = acp_session_id

            chunk_count = 0

            async def _on_acp_update(update: dict[str, Any]) -> None:
                nonlocal chunk_count
                text = _extract_message_chunk_text(update)
                if not text:
                    return
                await event_queue.enqueue_event(
                    TaskArtifactUpdateEvent(
                        task_id=task_key,
                        context_id=context_id,
                        artifact=Artifact(artifact_id="response", parts=[Part(text=text)]),
                        append=chunk_count > 0,
                        last_chunk=False,
                    )
                )
                chunk_count += 1

            try:
                prompt_result = await client.prompt(
                    acp_session_id,
                    context.get_user_input(),
                    on_update=_on_acp_update,
                )
            finally:
                if task_key:
                    self._active_sessions_by_task.pop(task_key, None)

            if prompt_result.get("stopReason") == "cancelled":
                await event_queue.enqueue_event(
                    TaskStatusUpdateEvent(
                        task_id=task_key,
                        context_id=context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
                    )
                )
                return

            await event_queue.enqueue_event(
                TaskArtifactUpdateEvent(
                    task_id=task_key,
                    context_id=context_id,
                    artifact=Artifact(artifact_id="response", parts=[Part(text="")]),
                    append=chunk_count > 0,
                    last_chunk=True,
                )
            )
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task_key,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                )
            )

        async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
            task_key = context.task_id or ""
            context_id = context.context_id or ""
            acp_session_id = self._active_sessions_by_task.get(task_key) or (
                self._sessions_by_context.get(context_id) if context_id else None
            )
            if acp_session_id is not None:
                await client.cancel(acp_session_id)
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task_key,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
                )
            )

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

    from litestar_mcp.a2a import A2AConfig, LitestarA2A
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
        agent_executor=_build_acp_a2a_executor(client, cwd),
        task_store=effective_task_store,
        agent_card=card,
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

"""A2A 1.0 protocol bridge for Agent and AgentGroup specifications."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse
from uuid import uuid4

import anyio

from litestar_mcp.core.exceptions import MissingDependencyError

try:
    from a2a.server.agent_execution import AgentExecutor, RequestContext
    from a2a.server.events import EventQueue
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import (
        AgentCapabilities,
        AgentCard,
        AgentInterface,
        AgentSkill,
        Artifact,
        Part,
        Task,
        TaskArtifactUpdateEvent,
        TaskState,
        TaskStatus,
        TaskStatusUpdateEvent,
    )
except ImportError as exc:  # pragma: no cover
    raise MissingDependencyError(package="a2a-sdk", extra="a2a") from exc

from litestar_mcp.a2a import A2AConfig, LitestarA2A
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.context import ToolContext

if TYPE_CHECKING:
    from collections.abc import Callable

    from a2a.server.context import ServerCallContext

__all__ = ("agent_to_a2a",)


def _extract_authenticated_user_id(user: Any) -> str | None:
    """Extract a stripped non-empty user identifier only when ``user`` is authenticated."""
    if isinstance(user, Mapping):
        if not bool(user.get("is_authenticated", True)):
            return None
        for key in ("user_id", "id", "sub", "user_name"):
            val = user.get(key)
            if val is not None and not isinstance(val, bool):
                text = str(val).strip()
                if text:
                    return text
        return None
    if user is not None and bool(getattr(user, "is_authenticated", True)):
        for attr in ("user_id", "id", "user_name"):
            val = getattr(user, attr, None)
            if val is not None and not isinstance(val, bool):
                text = str(val).strip()
                if text:
                    return text
    return None


def _extract_tenant(context: Any) -> str | None:
    """Extract a stripped non-empty tenant identifier from a call context."""
    raw_tenant = getattr(context, "tenant", None)
    if raw_tenant is None or isinstance(raw_tenant, bool):
        return None
    text = str(raw_tenant).strip()
    return text or None


def _default_owner_resolver(context: "ServerCallContext") -> str:
    """Resolve an owner identity string from an A2A ServerCallContext.

    Components are percent-encoded so literal colons inside tenant or user
    identifiers cannot collide, and unauthenticated callers with a tenant stay
    isolated under the ``anonymous:<tenant>`` namespace rather than colliding
    with authenticated user identifiers.
    """
    user_id = _extract_authenticated_user_id(getattr(context, "user", None))
    tenant_str = _extract_tenant(context)
    if user_id and tenant_str:
        return f"{quote(tenant_str, safe='')}:{quote(user_id, safe='')}"
    if user_id:
        return quote(user_id, safe="")
    if tenant_str:
        return f"anonymous:{quote(tenant_str, safe='')}"
    return "anonymous"


def _collect_agent_skills(agent_or_group: Agent | AgentGroup) -> list[AgentSkill]:
    """Collect deduplicated A2A ``AgentSkill`` entries across an agent or group."""
    agents_for_skills = (
        [agent_or_group]
        if isinstance(agent_or_group, Agent)
        else [agent_or_group.coordinator, *agent_or_group.specialists.values()]
    )
    skills_list: list[AgentSkill] = []
    seen_skill_ids: set[str] = set()
    for ag in agents_for_skills:
        for inst in ag.skill_instances:
            if hasattr(inst, "to_agent_skill"):
                data: dict[str, Any] = inst.to_agent_skill()
                skill_id = str(data.get("id", data["name"]))
                if skill_id in seen_skill_ids:
                    continue
                seen_skill_ids.add(skill_id)
                skills_list.append(
                    AgentSkill(
                        id=skill_id,
                        name=str(data["name"]),
                        description=str(data["description"]),
                        tags=list(data.get("tags", [])),
                        examples=list(data.get("examples", [])),
                    )
                )
    return skills_list


def agent_to_a2a(
    agent_or_group: Agent | AgentGroup,
    path: str = "/a2a",
    *,
    base_url: str,
    runtime: AgentRuntime | None = None,
    task_store: Any | None = None,
    owner_resolver: "Callable[[ServerCallContext], str] | None" = None,
    context_builder: Any | None = None,
    auth: Any | None = None,
    security_schemes: dict[str, Any] | None = None,
    security_requirements: list[Any] | None = None,
    route_opt: dict[str, Any] | None = None,
    agent_card_route_opt: dict[str, Any] | None = None,
    tenant_header: str | None = "X-A2A-Tenant",
    enable_http_json: bool = True,
) -> LitestarA2A:
    """Mount an Agent or AgentGroup as an A2A 1.0 Litestar plugin.

    Args:
        agent_or_group: Single agent or multi-agent group to expose over A2A.
        path: Route path or absolute URL for the A2A JSON-RPC endpoint.
        base_url: Required base URL used to construct the advertised AgentInterface
            when path is a relative route path.
        runtime: Optional AgentRuntime instance used to execute incoming requests.
            Defaults to AgentRuntime(target=agent_or_group).
        task_store: Optional A2A TaskStore override. Defaults to an owner-scoped
            InMemoryTaskStore.
        owner_resolver: Optional callable resolving owner string from ServerCallContext.
        context_builder: Optional ``(request, context)`` callback forwarded to
            ``A2AConfig.context_builder`` to authorize or customize the SDK call context.
        auth: Optional authentication policy merged into ``opt["auth"]`` on A2A transport routes.
        security_schemes: Optional OpenAPI/A2A security schemes for the AgentCard.
        security_requirements: Optional security requirements for the AgentCard.
        route_opt: Optional route ``opt`` mapping applied to A2A transport routes.
        agent_card_route_opt: Optional route ``opt`` mapping applied to the agent card route.
        tenant_header: Optional HTTP header name used as a fallback tenant source.
        enable_http_json: Whether to mount and advertise the A2A 1.0 HTTP+JSON transport.

    Returns:
        Configured LitestarA2A plugin instance.
    """
    effective_runtime = runtime if runtime is not None else AgentRuntime(target=agent_or_group)
    effective_resolver = owner_resolver or _default_owner_resolver
    effective_task_store = task_store or InMemoryTaskStore(owner_resolver=effective_resolver)

    agent = agent_or_group if isinstance(agent_or_group, Agent) else agent_or_group.coordinator
    agent_name = agent.name
    agent_description = agent.description or "Autonomous Litestar Agent"

    if path.startswith(("http://", "https://")):
        interface_url = path
        route_path = urlparse(path).path or "/a2a"
    else:
        route_path = path if path.startswith("/") else f"/{path}"
        interface_url = f"{base_url.rstrip('/')}{route_path}"

    skills_list = _collect_agent_skills(agent_or_group)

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

    card_kwargs: dict[str, Any] = {
        "name": agent_name,
        "description": agent_description,
        "version": "1.0.0",
        "default_input_modes": ["text/plain"],
        "default_output_modes": ["text/plain"],
        "skills": skills_list,
        "capabilities": AgentCapabilities(streaming=True),
        "supported_interfaces": supported_interfaces,
    }
    if security_schemes:
        card_kwargs["security_schemes"] = security_schemes
    if security_requirements:
        card_kwargs["security_requirements"] = security_requirements

    card = AgentCard(**card_kwargs)

    class _BridgeAgentExecutor(AgentExecutor):
        def __init__(self) -> None:
            self._active_scopes: dict[str, anyio.CancelScope] = {}

        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            if context.current_task is None:
                await event_queue.enqueue_event(
                    Task(
                        id=context.task_id or "",
                        context_id=context.context_id or "",
                        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                        history=[context.message] if context.message is not None else [],
                    )
                )
            user_input = context.get_user_input()
            call_context = getattr(context, "call_context", None)
            resolved_uid = (
                _extract_authenticated_user_id(getattr(call_context, "user", None))
                if call_context is not None
                else None
            )
            tenant_id = _extract_tenant(call_context) if call_context is not None else None
            user_obj: dict[str, Any] | None = {"id": resolved_uid} if resolved_uid is not None else None
            session_id = context.context_id or uuid4().hex
            tool_ctx = ToolContext(
                user=user_obj,
                tenant_id=tenant_id,
                session_id=context.context_id,
                turn_id=context.task_id,
            )

            task_key = context.task_id or ""
            cancel_scope = anyio.CancelScope()
            turn_res: Any = None
            if task_key:
                self._active_scopes[task_key] = cancel_scope
            try:
                with cancel_scope:
                    turn_res = await effective_runtime.run_turn(
                        TurnRequest(
                            user_message=user_input,
                            session_id=session_id,
                            turn_id=context.task_id or "a2a-turn",
                            context=tool_ctx,
                        )
                    )
            finally:
                if task_key and self._active_scopes.get(task_key) is cancel_scope:
                    self._active_scopes.pop(task_key, None)

            if cancel_scope.cancelled_caught or turn_res is None:
                return

            answer_text = turn_res.content

            await event_queue.enqueue_event(
                TaskArtifactUpdateEvent(
                    task_id=task_key,
                    context_id=context.context_id or "",
                    artifact=Artifact(artifact_id="response", parts=[Part(text=answer_text)]),
                    last_chunk=True,
                )
            )
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task_key,
                    context_id=context.context_id or "",
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                )
            )

        async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
            task_key = context.task_id or ""
            active_scope = self._active_scopes.get(task_key) if task_key else None
            if active_scope is not None:
                active_scope.cancel()
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task_key,
                    context_id=context.context_id or "",
                    status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
                )
            )

    request_handler = DefaultRequestHandler(
        agent_executor=_BridgeAgentExecutor(),
        task_store=effective_task_store,
        agent_card=card,
    )
    config = A2AConfig(
        path=route_path,
        auth=auth,
        context_builder=context_builder,
        route_opt=dict(route_opt) if route_opt is not None else {},
        agent_card_route_opt=dict(agent_card_route_opt) if agent_card_route_opt is not None else {},
        tenant_header=tenant_header,
        enable_http_json=enable_http_json,
    )
    return LitestarA2A(
        agent_card=card,
        request_handler=request_handler,
        config=config,
    )

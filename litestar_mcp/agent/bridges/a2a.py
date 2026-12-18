"""A2A 1.0 protocol bridge for Agent and AgentGroup specifications."""

import dataclasses
import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlparse
from uuid import uuid4

import anyio
import httpx2

from litestar_mcp.core.exceptions import MissingDependencyError

try:
    from a2a.client import A2ACardResolver, Client, ClientCallContext, ClientConfig, ClientFactory
    from a2a.server.agent_execution import AgentExecutor, RequestContext
    from a2a.server.events import EventQueue
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.types import (
        AgentCapabilities,
        AgentCard,
        AgentInterface,
        AgentSkill,
        Artifact,
        Message,
        Part,
        Role,
        SendMessageRequest,
        StreamResponse,
        Task,
        TaskArtifactUpdateEvent,
        TaskState,
        TaskStatus,
        TaskStatusUpdateEvent,
    )
    from a2a.utils import constants
except ImportError as exc:  # pragma: no cover
    raise MissingDependencyError(package="a2a-sdk", extra="a2a") from exc

from litestar_mcp.a2a import A2AConfig, BoundedInMemoryTaskStore, FileUriPolicy, LitestarA2A
from litestar_mcp.agent.runtime import AgentRuntime, TurnCancelledError, TurnRequest
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.tools import Tool
from litestar_mcp.mcp._network import validate_outbound_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from a2a.server.context import ServerCallContext

    from litestar_mcp.mcp._network import OutboundURLPolicy

__all__ = ("a2a_to_tools", "agent_to_a2a")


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


class _BridgeAgentExecutor(AgentExecutor):
    """A2A ``AgentExecutor`` dispatching turns through an ``AgentRuntime``."""

    def __init__(self, runtime: AgentRuntime, *, streaming: bool) -> None:
        self._runtime = runtime
        self._streaming = streaming
        self._active_executions: dict[str, tuple[anyio.CancelScope, anyio.Event]] = {}

    @staticmethod
    def _build_tool_context(context: RequestContext) -> ToolContext:
        call_context = getattr(context, "call_context", None)
        resolved_uid = (
            _extract_authenticated_user_id(getattr(call_context, "user", None)) if call_context is not None else None
        )
        tenant_id = _extract_tenant(call_context) if call_context is not None else None
        user_obj: dict[str, Any] | None = {"id": resolved_uid} if resolved_uid is not None else None
        return ToolContext(
            user=user_obj,
            tenant_id=tenant_id,
            session_id=context.context_id,
            turn_id=context.task_id,
        )

    @staticmethod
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

    @staticmethod
    async def _emit_status(
        event_queue: EventQueue,
        task_key: str,
        context_id: str,
        state: TaskState,
    ) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task_key,
                context_id=context_id,
                status=TaskStatus(state=state),
            )
        )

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
        session_id = context_id or uuid4().hex
        cancel_scope = anyio.CancelScope()
        cancel_event = anyio.Event()
        turn_req = TurnRequest(
            user_message=context.get_user_input(),
            session_id=session_id,
            turn_id=context.task_id or "a2a-turn",
            context=self._build_tool_context(context),
            cancel_event=cancel_event,
        )
        turn_res: Any = None
        chunk_count = 0
        had_error = False
        if task_key:
            self._active_executions[task_key] = (cancel_scope, cancel_event)
        try:
            with cancel_scope:
                if self._streaming:
                    async for frame in self._runtime.stream(turn_req):
                        if frame.event_type == "delta" and frame.text and not had_error:
                            await self._emit_artifact(
                                event_queue,
                                task_key,
                                context_id,
                                frame.text,
                                append=chunk_count > 0,
                                last_chunk=False,
                            )
                            chunk_count += 1
                        elif frame.event_type == "error" and not had_error:
                            had_error = True
                            await self._emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_FAILED)
                else:
                    turn_res = await self._runtime.run_turn(turn_req)
        except TurnCancelledError:
            return
        finally:
            if task_key:
                existing = self._active_executions.get(task_key)
                if existing is not None and existing[0] is cancel_scope:
                    self._active_executions.pop(task_key, None)

        if cancel_scope.cancelled_caught or cancel_event.is_set() or had_error:
            return

        if self._streaming:
            await self._emit_artifact(
                event_queue,
                task_key,
                context_id,
                "",
                append=chunk_count > 0,
                last_chunk=True,
            )
            await self._emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_COMPLETED)
            return

        if turn_res is None:
            return
        await self._emit_artifact(
            event_queue,
            task_key,
            context_id,
            turn_res.content,
            append=False,
            last_chunk=True,
        )
        await self._emit_status(event_queue, task_key, context_id, TaskState.TASK_STATE_COMPLETED)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_key = context.task_id or ""
        active = self._active_executions.get(task_key) if task_key else None
        if active is not None:
            active_scope, active_event = active
            active_event.set()
            active_scope.cancel()
        await self._emit_status(event_queue, task_key, context.context_id or "", TaskState.TASK_STATE_CANCELED)


def _build_agent_card(
    agent_or_group: Agent | AgentGroup,
    *,
    interface_url: str,
    enable_http_json: bool,
    streaming: bool,
    security_schemes: dict[str, Any] | None,
    security_requirements: list[Any] | None,
) -> AgentCard:
    """Build an A2A 1.0 ``AgentCard`` from an ``Agent`` or ``AgentGroup``."""
    agent = agent_or_group if isinstance(agent_or_group, Agent) else agent_or_group.coordinator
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
        "name": agent.name,
        "description": agent.description or "Autonomous Litestar Agent",
        "version": "1.0.0",
        "default_input_modes": ["text/plain"],
        "default_output_modes": ["text/plain"],
        "skills": _collect_agent_skills(agent_or_group),
        "capabilities": AgentCapabilities(streaming=streaming),
        "supported_interfaces": supported_interfaces,
    }
    if security_schemes:
        card_kwargs["security_schemes"] = security_schemes
    if security_requirements:
        card_kwargs["security_requirements"] = security_requirements
    return AgentCard(**card_kwargs)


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
    streaming: bool = True,
    file_uri_policy: FileUriPolicy | None = None,
    max_tasks: int = 1024,
    task_ttl_seconds: float = 3600.0,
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
            BoundedInMemoryTaskStore.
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
        streaming: Whether to stream incremental artifact chunks from ``AgentRuntime.stream``.
        file_uri_policy: Optional ``FileUriPolicy`` enforced on inbound A2A file parts.
        max_tasks: Maximum number of tasks retained per owner in the default store.
        task_ttl_seconds: Time-to-live in seconds for tasks retained in the default store.

    Returns:
        Configured LitestarA2A plugin instance.
    """
    effective_runtime = runtime if runtime is not None else AgentRuntime(target=agent_or_group)
    effective_resolver = owner_resolver or _default_owner_resolver
    effective_task_store = task_store or BoundedInMemoryTaskStore(
        owner_resolver=effective_resolver,
        max_tasks=max_tasks,
        ttl_seconds=task_ttl_seconds,
    )

    if path.startswith(("http://", "https://")):
        interface_url = path
        route_path = urlparse(path).path or "/a2a"
    else:
        route_path = path if path.startswith("/") else f"/{path}"
        interface_url = f"{base_url.rstrip('/')}{route_path}"

    card = _build_agent_card(
        agent_or_group,
        interface_url=interface_url,
        enable_http_json=enable_http_json,
        streaming=streaming,
        security_schemes=security_schemes,
        security_requirements=security_requirements,
    )
    request_handler = DefaultRequestHandler(
        agent_executor=_BridgeAgentExecutor(effective_runtime, streaming=streaming),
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
        file_uri_policy=file_uri_policy,
        max_tasks=max_tasks,
        task_ttl_seconds=task_ttl_seconds,
    )
    return LitestarA2A(
        agent_card=card,
        request_handler=request_handler,
        config=config,
    )


def _validate_card_urls(card: AgentCard, url_policy: "OutboundURLPolicy") -> None:
    """Validate every endpoint URL advertised by an ``AgentCard`` against ``url_policy``."""
    for interface in getattr(card, "supported_interfaces", ()) or ():
        interface_url = getattr(interface, "url", None)
        if isinstance(interface_url, str) and interface_url:
            validate_outbound_url(interface_url, policy=url_policy)
    legacy_url = getattr(card, "url", None)
    if isinstance(legacy_url, str) and legacy_url:
        validate_outbound_url(legacy_url, policy=url_policy)


async def _discover_agent_card(
    url: str,
    *,
    httpx_client: "httpx2.AsyncClient | None",
    relative_card_path: str | None,
) -> AgentCard:
    """Resolve an ``AgentCard`` from a remote A2A agent URL."""
    if relative_card_path is None:
        parsed = urlparse(url)
        discovery_base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.path not in ("", "/") else url.rstrip("/")
    else:
        discovery_base_url = url.rstrip("/")

    if httpx_client is not None:
        resolver = A2ACardResolver(cast("Any", httpx_client), discovery_base_url)
        return await resolver.get_agent_card(relative_card_path=relative_card_path)

    async with httpx2.AsyncClient() as temp_client:
        resolver = A2ACardResolver(cast("Any", temp_client), discovery_base_url)
        return await resolver.get_agent_card(relative_card_path=relative_card_path)


def _extract_parts_text(parts: Any) -> list[str]:
    """Collect non-empty text strings from a sequence of A2A ``Part`` objects."""
    texts: list[str] = []
    for part in parts or ():
        text = getattr(part, "text", None)
        if isinstance(text, str) and text:
            texts.append(text)
    return texts


def _extract_event_details(
    event: Any,
) -> tuple[str | None, str | None, str | None, list[str], list[str]]:
    """Extract ``(task_id, context_id, state_name, stream_chunks, task_chunks)`` from an A2A event."""
    payload: Any = event
    if isinstance(event, StreamResponse):
        payload_kind = event.WhichOneof("payload")
        if payload_kind == "artifact_update":
            payload = event.artifact_update
        elif payload_kind == "status_update":
            payload = event.status_update
        elif payload_kind == "message":
            payload = event.message
        elif payload_kind == "task":
            payload = event.task
        else:
            return None, None, None, [], []

    if isinstance(payload, TaskArtifactUpdateEvent):
        return (
            payload.task_id or None,
            payload.context_id or None,
            None,
            _extract_parts_text(payload.artifact.parts),
            [],
        )
    if isinstance(payload, TaskStatusUpdateEvent):
        has_status = payload.HasField("status")
        state_name = TaskState.Name(payload.status.state) if has_status else None
        return payload.task_id or None, payload.context_id or None, state_name, [], []
    if isinstance(payload, Message):
        return (
            payload.task_id or None,
            payload.context_id or None,
            None,
            _extract_parts_text(payload.parts),
            [],
        )
    if isinstance(payload, Task):
        has_status = payload.HasField("status")
        state_name = TaskState.Name(payload.status.state) if has_status else None
        task_chunks: list[str] = []
        for artifact in payload.artifacts:
            task_chunks.extend(_extract_parts_text(artifact.parts))
        return payload.id or None, payload.context_id or None, state_name, [], task_chunks
    return None, None, None, [], []


async def _resolve_a2a_target(
    client_or_url: "str | AgentCard | Client",
    *,
    httpx_client: "httpx2.AsyncClient | None",
    relative_card_path: str | None,
    url_policy: "OutboundURLPolicy | None",
) -> tuple[AgentCard | None, Client | None]:
    """Resolve ``client_or_url`` into ``(card, caller_client)`` and enforce ``url_policy``."""
    card: AgentCard | None = None
    caller_client: Client | None = None

    if isinstance(client_or_url, str):
        if url_policy is not None:
            validate_outbound_url(client_or_url, policy=url_policy)
        card = await _discover_agent_card(
            client_or_url,
            httpx_client=httpx_client,
            relative_card_path=relative_card_path,
        )
    elif isinstance(client_or_url, AgentCard):
        card = client_or_url
    elif isinstance(client_or_url, Client) or callable(getattr(client_or_url, "send_message", None)):
        caller_client = cast("Client", client_or_url)
        maybe_card = getattr(caller_client, "_card", None)
        if isinstance(maybe_card, AgentCard):
            card = maybe_card
    else:
        msg = f"Expected URL string, AgentCard, or A2A Client, got {type(client_or_url).__name__}"
        raise TypeError(msg)

    if card is not None and url_policy is not None:
        _validate_card_urls(card, url_policy)

    return card, caller_client


def _resolve_client_config(
    *,
    streaming: bool,
    httpx_client: "httpx2.AsyncClient | None",
    client_config: "ClientConfig | None",
) -> ClientConfig:
    """Build an effective ``ClientConfig`` preserving caller-supplied HTTP clients."""
    if client_config is None:
        return ClientConfig(streaming=streaming, httpx_client=cast("Any", httpx_client))
    if httpx_client is not None and client_config.httpx_client is None:
        return dataclasses.replace(client_config, httpx_client=cast("Any", httpx_client))
    return client_config


async def _collect_a2a_response(
    active_client: Client,
    request: SendMessageRequest,
    *,
    call_context: ClientCallContext | None,
    on_event: "Callable[[Any], Any] | None",
) -> tuple[str | None, str | None, str | None, str]:
    """Send an A2A ``SendMessageRequest`` and aggregate streamed text and metadata."""
    task_id: str | None = None
    resolved_context_id: str | None = None
    state_name: str | None = None
    stream_chunks: list[str] = []
    task_chunks: list[str] = []
    stream = (
        active_client.send_message(request, context=call_context)
        if call_context is not None
        else active_client.send_message(request)
    )
    async for event in stream:
        if on_event is not None:
            res = on_event(event)
            if inspect.isawaitable(res):
                await res
        ev_task_id, ev_context_id, ev_state, ev_stream, ev_task = _extract_event_details(event)
        if ev_task_id is not None:
            task_id = ev_task_id
        if ev_context_id is not None:
            resolved_context_id = ev_context_id
        if ev_state is not None:
            state_name = ev_state
        if ev_stream:
            stream_chunks.extend(ev_stream)
        if ev_task:
            task_chunks.extend(ev_task)
    chunks = stream_chunks or task_chunks
    return task_id, resolved_context_id, state_name, "".join(chunks)


async def a2a_to_tools(
    client_or_url: "str | AgentCard | Client",
    *,
    name: "str | None" = None,
    description: "str | None" = None,
    streaming: "bool" = True,
    httpx_client: "httpx2.AsyncClient | None" = None,
    client_config: "ClientConfig | None" = None,
    relative_card_path: "str | None" = None,
    context_id: "str | None" = None,
    on_event: "Callable[[Any], Any] | None" = None,
    url_policy: "OutboundURLPolicy | None" = None,
) -> "list[Tool]":
    """Wrap a remote A2A agent URL, ``AgentCard``, or ``Client`` as an executable ``Tool``.

    Args:
        client_or_url: Remote A2A agent URL, resolved ``AgentCard``, or pre-built ``a2a.client.Client``.
        name: Optional logical tool name overriding the discovered card name.
        description: Optional tool description overriding the discovered card description.
        streaming: Whether newly constructed clients request streaming A2A responses.
        httpx_client: Optional caller-owned ``httpx2.AsyncClient`` reused without closing.
        client_config: Optional ``a2a.client.ClientConfig`` overriding default client settings.
        relative_card_path: Optional agent card path relative to ``client_or_url`` when resolving a URL.
        context_id: Optional default A2A context identifier pinned on tool calls.
        on_event: Optional sync or async callback invoked for every streamed A2A response event.
        url_policy: Optional ``OutboundURLPolicy`` enforced on URL targets and discovered card endpoints.

    Returns:
        Single-element list containing the constructed ``Tool``.

    Raises:
        TypeError: If ``client_or_url`` is not a URL string, ``AgentCard``, or A2A ``Client``.
        URLPolicyError: If ``url_policy`` rejects the target URL or any endpoint in the ``AgentCard``.
    """
    effective_httpx = (
        httpx_client
        if httpx_client is not None
        else (cast("httpx2.AsyncClient | None", client_config.httpx_client) if client_config is not None else None)
    )
    card, caller_client = await _resolve_a2a_target(
        client_or_url,
        httpx_client=effective_httpx,
        relative_card_path=relative_card_path,
        url_policy=url_policy,
    )
    effective_client_config = _resolve_client_config(
        streaming=streaming,
        httpx_client=effective_httpx,
        client_config=client_config,
    )

    tool_name = name or (card.name if card is not None and card.name else "a2a_agent")
    tool_description = (
        description
        if description is not None
        else (
            (card.description if card is not None and card.description else None)
            or "Send a prompt to a remote A2A agent and return its response."
        )
    )
    pinned_context_id = context_id
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Prompt text to send to the remote A2A agent.",
            },
            "context_id": {
                "type": "string",
                "description": "Optional A2A context identifier.",
            },
        },
        "required": ["prompt"],
    }

    async def _invoke_a2a_agent(prompt: str, context_id: str | None = None) -> dict[str, Any]:
        active_context_id = context_id if context_id is not None else pinned_context_id
        message_kwargs: dict[str, Any] = {
            "message_id": uuid4().hex,
            "role": Role.ROLE_USER,
            "parts": [Part(text=prompt)],
        }
        if active_context_id:
            message_kwargs["context_id"] = active_context_id
        request = SendMessageRequest(message=Message(**message_kwargs))

        if caller_client is not None:
            task_id, resolved_context_id, state_name, text = await _collect_a2a_response(
                caller_client,
                request,
                call_context=None,
                on_event=on_event,
            )
        else:
            if card is None:
                msg = "AgentCard is required to construct an A2A Client"
                raise RuntimeError(msg)
            call_context: ClientCallContext | None = None
            shared_http = effective_client_config.httpx_client
            if shared_http is not None and constants.VERSION_HEADER not in shared_http.headers:
                call_context = ClientCallContext(
                    service_parameters={constants.VERSION_HEADER: constants.PROTOCOL_VERSION_CURRENT}
                )
            async with ClientFactory(effective_client_config).create(card) as managed_client:
                task_id, resolved_context_id, state_name, text = await _collect_a2a_response(
                    managed_client,
                    request,
                    call_context=call_context,
                    on_event=on_event,
                )

        return {
            "task_id": task_id,
            "context_id": resolved_context_id or active_context_id,
            "state": state_name,
            "text": text,
        }

    return [
        Tool.from_schema(
            name=tool_name,
            description=tool_description,
            parameters=parameters,
            call=_invoke_a2a_agent,
        )
    ]

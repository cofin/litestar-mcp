"""MCP protocol bridge for Agent and AgentGroup instances."""

import copy
from collections.abc import Callable, Mapping, Sequence
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx2
from litestar import Litestar, Request
from litestar.exceptions import SerializationException
from litestar.handlers import BaseRouteHandler

from litestar_mcp._compat import find_owning_app, resolve_handler_tags
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.agent.workflow import WorkflowContext, WorkflowEngine, _collect_workflow_edges
from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.schema_builder import (
    cached_schema_for_handler,
    type_to_json_schema,
    type_to_output_schema,
    unwrap_root_object_schema,
)
from litestar_mcp.core.serialization import decode_json, to_json
from litestar_mcp.core.tools import Tool
from litestar_mcp.mcp.client import MCPStreamableHTTPClient
from litestar_mcp.mcp.config import MCPConfig
from litestar_mcp.mcp.content import (
    MCPBlobResource,
    MCPInputRequiredResult,
    MCPResourceLink,
    MCPToolResult,
    normalize_content_block,
    normalize_content_blocks,
)
from litestar_mcp.mcp.executor import MCPToolErrorResult, blank_http_scope, execute_tool
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.registry import (
    is_model_visible_tool_meta,
    resolve_descriptor_fields,
    resolve_tool_annotations,
    resolve_tool_output_schema,
)
from litestar_mcp.mcp.service import MCPRequestContext, _validate_tool_arguments
from litestar_mcp.mcp.skill_controller import SkillController
from litestar_mcp.mcp.transports.base import MCPClientTransport
from litestar_mcp.utils import (
    clean_icons,
    clean_meta,
    clean_title,
    get_handler_function,
    get_mcp_metadata,
    render_description,
    should_include_handler,
)
from litestar_mcp.utils.handler_signature import get_typed_tool_parameters

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from litestar_mcp.agent.workflow import DynamicWorkflow
    from litestar_mcp.mcp.config import MCPOptKeys

DEFAULT_MAX_OUTPUT_SCHEMA_CHARS = 16_384

__all__ = (
    "DEFAULT_MAX_OUTPUT_SCHEMA_CHARS",
    "agent_to_mcp",
    "discover_mcp_tools",
    "mcp_to_tools",
    "workflow_to_mcp",
)


def _validate_max_output_schema_chars(max_output_schema_chars: int) -> int:
    """Validate that `max_output_schema_chars` is a positive non-boolean integer."""
    if isinstance(max_output_schema_chars, bool) or max_output_schema_chars <= 0:
        msg = "max_output_schema_chars must be a positive integer"
        raise ValueError(msg)
    return max_output_schema_chars


def _filter_output_schema(
    output_schema: dict[str, Any] | None,
    *,
    include_output_schema: bool,
    max_output_schema_chars: int,
) -> dict[str, Any] | None:
    """Return `output_schema` when enabled and within `max_output_schema_chars`, else `None`."""
    if not include_output_schema or output_schema is None:
        return None
    if len(to_json(output_schema)) > max_output_schema_chars:
        return None
    return output_schema


def _resolve_bridge_output_schema(raw_output_schema: Any) -> dict[str, Any] | None:
    """Resolve an optional `output_schema` mapping or Python type into a root object schema."""
    if raw_output_schema is None:
        return None
    if isinstance(raw_output_schema, Mapping):
        return unwrap_root_object_schema(dict(raw_output_schema))
    return type_to_output_schema(raw_output_schema)


def _tool_with_filtered_output_schema(
    tool_obj: Tool,
    *,
    include_output_schema: bool,
    max_output_schema_chars: int,
) -> Tool:
    """Return `tool_obj` or a copy with `output_schema` cleared when excluded or oversized."""
    if tool_obj.output_schema is None:
        return tool_obj
    if (
        _filter_output_schema(
            tool_obj.output_schema,
            include_output_schema=include_output_schema,
            max_output_schema_chars=max_output_schema_chars,
        )
        is not None
    ):
        return tool_obj
    if tool_obj.has_raw_schema:
        return Tool.from_schema(
            name=tool_obj.name,
            description=tool_obj.description,
            parameters=tool_obj.parameters,
            call=tool_obj.fn,
            title=tool_obj.title,
            output_schema=None,
            annotations=tool_obj.annotations,
            icons=tool_obj.icons,
            meta=tool_obj.meta,
        )
    return Tool(
        tool_obj.fn,
        name=tool_obj.name,
        title=tool_obj.title,
        description=tool_obj.description,
        dependencies=tool_obj.dependencies,
        output_schema=None,
        annotations=tool_obj.annotations,
        icons=tool_obj.icons,
        meta=tool_obj.meta,
        bound_instance=tool_obj.bound_instance,
    )


def _build_agent_tool_plugin(
    agent_or_group: Agent | AgentGroup,
    path: str,
    *,
    runtime: AgentRuntime | None,
    name: str | None,
    description: str | None,
) -> LitestarMCP:
    """Build a single-tool `LitestarMCP` plugin wrapping `AgentRuntime.run_turn`."""
    effective_runtime = runtime if runtime is not None else AgentRuntime(target=agent_or_group)
    root_agent = agent_or_group if isinstance(agent_or_group, Agent) else agent_or_group.coordinator
    tool_name = name or root_agent.name
    tool_description = description or root_agent.description or f"Invoke agent {root_agent.name}"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Prompt text for the agent."},
            "session_id": {"type": "string", "description": "Optional conversation session identifier."},
        },
        "required": ["prompt"],
    }
    output_schema = _resolve_bridge_output_schema(root_agent.output_schema)

    async def _invoke_agent_tool(
        prompt: str,
        session_id: str | None = None,
        *,
        _tool_context: ToolContext | None = None,
    ) -> Any:
        turn_res = await effective_runtime.run_turn(
            TurnRequest(
                user_message=prompt,
                session_id=session_id,
                context=_tool_context,
            )
        )
        if output_schema is not None and isinstance(turn_res.output, str):
            try:
                parsed = decode_json(turn_res.output)
            except (SerializationException, ValueError):
                return turn_res.output
            if isinstance(parsed, dict):
                return parsed
        return turn_res.output

    if output_schema is None:
        _invoke_agent_tool.__annotations__["return"] = str

    plugin = LitestarMCP(config=MCPConfig(base_path=path))
    plugin.register_tool(
        Tool.from_schema(
            name=tool_name,
            description=tool_description,
            parameters=parameters,
            call=_invoke_agent_tool,
            output_schema=output_schema,
        )
    )
    return plugin


def agent_to_mcp(
    agent_or_group: Agent | AgentGroup,
    path: str = "/mcp",
    *,
    mode: Literal["catalog", "tool"] = "catalog",
    runtime: AgentRuntime | None = None,
    name: str | None = None,
    description: str | None = None,
) -> LitestarMCP:
    """Expose an Agent or AgentGroup as a LitestarMCP plugin in catalog or single-tool mode.

    Args:
        agent_or_group: Target `Agent` or `AgentGroup` to expose over MCP.
        path: Base HTTP path mounted by `LitestarMCP`.
        mode: `"catalog"` (default) exposes all tools and skills individually; `"tool"`
            exposes a single MCP tool invoking `AgentRuntime.run_turn`.
        runtime: Optional pre-configured `AgentRuntime` used when `mode="tool"`.
        name: Optional override for the registered tool name when `mode="tool"`.
        description: Optional override for the registered tool description when `mode="tool"`.

    Returns:
        Configured `LitestarMCP` plugin instance.

    Raises:
        ValueError: If `mode` is not `"catalog"` or `"tool"`.
    """
    if mode not in {"catalog", "tool"}:
        msg = f"Unsupported agent_to_mcp mode: {mode!r}; expected 'catalog' or 'tool'"  # type: ignore[unreachable]
        raise ValueError(msg)

    if mode == "tool":
        return _build_agent_tool_plugin(
            agent_or_group,
            path,
            runtime=runtime,
            name=name,
            description=description,
        )

    agents: list[Agent] = (
        [agent_or_group]
        if isinstance(agent_or_group, Agent)
        else [agent_or_group.coordinator, *agent_or_group.specialists.values()]
    )

    skills_list: list[type[Any]] = []
    seen_skills: set[type[Any]] = set()
    skill_tool_names: set[str] = set()
    for ag in agents:
        for s in ag.skills:
            ctrl_type = s if isinstance(s, type) else type(s)
            if ctrl_type not in seen_skills:
                seen_skills.add(ctrl_type)
                skills_list.append(ctrl_type)
        for s_inst in ag.skill_instances:
            if hasattr(s_inst, "get_tools"):
                for skill_tool in s_inst.get_tools():
                    skill_tool_names.add(skill_tool.name)

    config = MCPConfig(base_path=path, skill_controllers=skills_list)
    plugin = LitestarMCP(config=config)

    registered_names: set[str] = set()
    for ag in agents:
        for t in ag.tool_set:
            if t.name in registered_names or t.name in skill_tool_names:
                continue
            plugin.register_tool(t)
            registered_names.add(t.name)

    return plugin


def _resolve_workflow_parameters(raw_input_schema: Any) -> dict[str, Any]:
    """Build the input JSON Schema dictionary for a `DynamicWorkflow` MCP tool."""
    if raw_input_schema is None:
        return {
            "type": "object",
            "properties": {"input": {"type": "object", "description": "Initial workflow state mapping."}},
            "additionalProperties": True,
        }
    if isinstance(raw_input_schema, Mapping):
        return unwrap_root_object_schema(dict(raw_input_schema))
    return type_to_json_schema(raw_input_schema)


def _workflow_progress_total(workflow: "DynamicWorkflow") -> float | None:
    """Omit the total when routing can revisit nodes."""
    graph = TopologicalSorter({name: node.depends_on for name, node in workflow.nodes.items()})
    for edge in _collect_workflow_edges(workflow):
        graph.add(edge.target, edge.source)
    try:
        graph.prepare()
    except CycleError:
        return None
    return float(len(workflow.nodes))


async def _run_workflow_for_mcp(
    workflow: "DynamicWorkflow",
    engine: WorkflowEngine,
    initial_state: dict[str, Any],
    *,
    has_output_schema: bool,
    tool_ctx: ToolContext | None = None,
    mcp_ctx: MCPRequestContext | None = None,
) -> dict[str, Any]:
    """Execute `workflow` through `engine`, streaming `notifications/progress` when requested."""
    run_id = ""
    outputs: dict[str, Any] = {}
    final_ctx: WorkflowContext | None = None

    if mcp_ctx is not None and mcp_ctx.progress_token is not None:
        total_nodes = _workflow_progress_total(workflow)
        completed_count = 0
        async for event in engine.stream_run(workflow, initial_state, tool_context=tool_ctx):
            run_id = event.run_id
            if event.event_type == "node_completed":
                if event.node_name is not None:
                    outputs[event.node_name] = event.output
                completed_count += 1
                message = f"Completed {event.node_name}" if event.node_name is not None else "Node completed"
                await mcp_ctx.report_progress(float(completed_count), total=total_nodes, message=message)
            elif event.event_type == "node_skipped":
                completed_count += 1
                message = f"Skipped {event.node_name}" if event.node_name is not None else "Node skipped"
                await mcp_ctx.report_progress(float(completed_count), total=total_nodes, message=message)

            event_ctx = event.context
            if isinstance(event_ctx, WorkflowContext):
                final_ctx = event_ctx
            elif isinstance(event.output, WorkflowContext):
                final_ctx = event.output

        if final_ctx is not None:
            outputs.update(final_ctx.node_outputs)
    else:
        final_ctx = await engine.execute_run(workflow, initial_state, tool_context=tool_ctx)
        run_id = final_ctx.run_id
        outputs = dict(final_ctx.node_outputs)

    if final_ctx is not None and final_ctx.status != "completed":
        raise MCPToolErrorResult({"error": f"Workflow {final_ctx.status}", "run_id": run_id}, status_code=409)
    if has_output_schema:
        return dict(final_ctx.state) if final_ctx is not None else outputs
    return {"run_id": run_id, "outputs": outputs}


def workflow_to_mcp(
    workflow: "DynamicWorkflow",
    path: str = "/mcp",
    *,
    engine: WorkflowEngine | None = None,
    name: str | None = None,
    description: str | None = None,
) -> LitestarMCP:
    """Expose a `DynamicWorkflow` as a single MCP tool emitting `notifications/progress` updates.

    Args:
        workflow: Workflow graph to execute on tool invocation.
        path: Base HTTP path mounted by `LitestarMCP`.
        engine: Optional pre-configured `WorkflowEngine` instance.
        name: Optional override for the registered tool name.
        description: Optional override for the registered tool description.

    Returns:
        Configured `LitestarMCP` plugin instance exposing `workflow` as one tool.
    """
    effective_engine = engine if engine is not None else WorkflowEngine()
    tool_name = name or workflow.name
    tool_description = description or f"Execute workflow {workflow.name}"
    raw_input_schema = workflow.input_schema
    parameters = _resolve_workflow_parameters(raw_input_schema)
    raw_output_schema = workflow.output_schema
    output_schema = _resolve_bridge_output_schema(raw_output_schema)

    async def _invoke_workflow_tool(
        *,
        _tool_context: ToolContext | None = None,
        _mcp_context: MCPRequestContext | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if raw_input_schema is not None:
            initial_state = dict(kwargs)
        elif isinstance(kwargs.get("input"), Mapping):
            initial_state = dict(kwargs["input"])
        else:
            initial_state = dict(kwargs)
        return await _run_workflow_for_mcp(
            workflow,
            effective_engine,
            initial_state,
            has_output_schema=raw_output_schema is not None,
            tool_ctx=_tool_context,
            mcp_ctx=_mcp_context,
        )

    plugin = LitestarMCP(config=MCPConfig(base_path=path))
    plugin.register_tool(
        Tool.from_schema(
            name=tool_name,
            description=tool_description,
            parameters=parameters,
            call=_invoke_workflow_tool,
            output_schema=output_schema,
        )
    )
    return plugin


def mcp_to_tools(
    client: MCPStreamableHTTPClient | MCPClientTransport | LitestarMCP | Any,
    *,
    tools: Sequence[Any] | None = None,
    include_app_only: bool = False,
    include_output_schema: bool = True,
    max_output_schema_chars: int = DEFAULT_MAX_OUTPUT_SCHEMA_CHARS,
) -> list[Tool]:
    """Convert remote tools from an MCP client, transport, ClientGroup, or LitestarMCP plugin into Tools.

    Args:
        client: An `MCPStreamableHTTPClient`, any `MCPClientTransport` (including
            `StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`,
            and `ClientGroup`), a local `LitestarMCP` plugin, or a compatible duck-typed client.
        tools: Optional explicit sequence of remote tool descriptors. When omitted, reads
            cached descriptors from `client.tools`.
        include_app_only: When `True`, include SEP-1865 app-only tools whose `_meta.ui.visibility`
            omits `"model"`.
        include_output_schema: When `False`, omit `output_schema` from converted `Tool` instances.
        max_output_schema_chars: Maximum serialized JSON length allowed for a tool's `output_schema`
            before it is dropped (`None`).

    Returns:
        List of executable `Tool` instances backed by `client`.
    """
    _validate_max_output_schema_chars(max_output_schema_chars)
    if isinstance(client, LitestarMCP):
        return _collect_litestar_mcp_tools(
            client,
            include_app_only=include_app_only,
            include_output_schema=include_output_schema,
            max_output_schema_chars=max_output_schema_chars,
        )

    converted: list[Tool] = []
    raw_tools: Any = tools
    if raw_tools is None:
        raw_tools = getattr(client, "tools", [])
        if callable(raw_tools):
            raw_tools = raw_tools()

    if isinstance(raw_tools, Sequence) and not isinstance(raw_tools, (str, bytes)):
        for item in raw_tools:
            name, description, schema, annotations, output_schema, title, icons, meta = _extract_remote_tool_spec(item)
            if not is_model_visible_tool_meta(meta, include_app_only=include_app_only):
                continue
            filtered_output_schema = _filter_output_schema(
                output_schema,
                include_output_schema=include_output_schema,
                max_output_schema_chars=max_output_schema_chars,
            )
            converted.append(
                Tool.from_schema(
                    name=name,
                    description=description,
                    parameters=schema,
                    call=_make_remote_call(client, name),
                    annotations=annotations,
                    output_schema=filtered_output_schema,
                    title=title,
                    icons=icons,
                    meta=meta,
                )
            )

    return converted


class _ScopedStreamableHTTPClient:
    """Ephemeral `MCPStreamableHTTPClient` facade opening and closing a client per `call_tool`."""

    __slots__ = ("_endpoint",)

    def __init__(self, endpoint: str) -> None:
        """Initialize a scoped client factory bound to `endpoint`."""
        self._endpoint = endpoint

    async def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Open a scoped `MCPStreamableHTTPClient` for one `call_tool` invocation and close it."""
        async with MCPStreamableHTTPClient(endpoint=self._endpoint) as call_client:
            return await call_client.call_tool(name, arguments)


async def discover_mcp_tools(
    client_or_url: MCPStreamableHTTPClient | MCPClientTransport | httpx2.AsyncClient | str,
    *,
    url: str = "/mcp",
    include_app_only: bool = False,
    initialize: bool = False,
    include_output_schema: bool = True,
    max_output_schema_chars: int = DEFAULT_MAX_OUTPUT_SCHEMA_CHARS,
) -> list[Tool]:
    """Asynchronously discover tools from an MCP client, transport, ClientGroup, httpx2 client, or URL.

    Caller-owned `MCPStreamableHTTPClient`, `MCPClientTransport`, `ClientGroup`, and
    `httpx2.AsyncClient` instances are never closed by this helper because the returned `Tool`
    instances invoke `client.call_tool(...)` on later turns. When `client_or_url` is a URL string,
    discovery runs inside a scoped `MCPStreamableHTTPClient` context and each returned `Tool`
    opens and closes its own `MCPStreamableHTTPClient` per call so no HTTP pool is leaked.

    Args:
        client_or_url: An `MCPStreamableHTTPClient`, any `MCPClientTransport` (including
            `StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`,
            and `ClientGroup`), an `httpx2.AsyncClient`, or an MCP Streamable HTTP URL string.
        url: Endpoint path or URL used when `client_or_url` is an `httpx2.AsyncClient`.
        include_app_only: When `True`, include SEP-1865 app-only tools whose `_meta.ui.visibility`
            omits `"model"`.
        initialize: When `True`, run `await client.initialize()` before listing tools.
        include_output_schema: When `False`, omit `output_schema` from discovered `Tool` instances.
        max_output_schema_chars: Maximum serialized JSON length allowed for a tool's `output_schema`
            before it is dropped (`None`).

    Returns:
        List of executable `Tool` instances wrapping discovered model-visible tools.

    Raises:
        TypeError: If `client_or_url` is not a supported client, transport, or URL string.
        ValueError: If `max_output_schema_chars` is not a positive integer.
    """
    _validate_max_output_schema_chars(max_output_schema_chars)
    if isinstance(client_or_url, (MCPStreamableHTTPClient, MCPClientTransport, httpx2.AsyncClient)):
        active_client: MCPStreamableHTTPClient | MCPClientTransport = (
            MCPStreamableHTTPClient(endpoint=url, client=client_or_url)
            if isinstance(client_or_url, httpx2.AsyncClient)
            else client_or_url
        )
        if initialize:
            await active_client.initialize()
        raw_tools = await active_client.list_tools()
        return mcp_to_tools(
            active_client,
            tools=raw_tools,
            include_app_only=include_app_only,
            include_output_schema=include_output_schema,
            max_output_schema_chars=max_output_schema_chars,
        )

    raw_target: Any = client_or_url
    if not isinstance(raw_target, str):
        msg = f"Unsupported MCP client or URL target: {type(raw_target).__name__}"
        raise TypeError(msg)

    async with MCPStreamableHTTPClient(endpoint=client_or_url) as discovery_client:
        if initialize:
            await discovery_client.initialize()
        raw_tools = await discovery_client.list_tools()
    return mcp_to_tools(
        _ScopedStreamableHTTPClient(client_or_url),
        tools=raw_tools,
        include_app_only=include_app_only,
        include_output_schema=include_output_schema,
        max_output_schema_chars=max_output_schema_chars,
    )


def _make_remote_call(client: Any, target_name: str) -> Callable[..., Any]:
    """Build an async delegate invoking `client.call_tool` for a discovered remote tool."""
    call_tool = getattr(client, "call_tool", None)
    if not callable(call_tool):
        msg = f"MCP client {type(client).__name__!r} must provide a callable 'call_tool' method"
        raise TypeError(msg)

    call_fn = cast("Callable[[str, Mapping[str, Any]], Awaitable[Any]]", call_tool)

    async def _remote_call(**kwargs: Any) -> Any:
        return await call_fn(target_name, kwargs)

    return _remote_call


def _extract_remote_tool_spec(
    item: Any,
) -> tuple[
    str,
    str,
    dict[str, Any],
    dict[str, Any] | None,
    dict[str, Any] | None,
    str | None,
    list[dict[str, Any]] | None,
    dict[str, Any] | None,
]:
    """Extract full SEP-1865 and MCP tool descriptor fields from a remote dict or object."""
    if isinstance(item, Mapping):
        name = str(item.get("name", "tool"))
        raw_desc: Any = item.get("description")
        raw_schema: Any = item.get("inputSchema") or item.get("parameters")
        raw_annotations: Any = item.get("annotations")
        raw_output: Any = item.get("outputSchema") if "outputSchema" in item else item.get("output_schema")
        raw_title: Any = item.get("title")
        raw_icons: Any = item.get("icons")
        raw_meta: Any = item.get("_meta") if "_meta" in item else item.get("meta")
    else:
        name = str(getattr(item, "name", item))
        raw_desc = getattr(item, "description", None)
        raw_schema = getattr(item, "inputSchema", None) or getattr(item, "parameters", None)
        raw_annotations = getattr(item, "annotations", None)
        raw_output = getattr(item, "outputSchema", None)
        if raw_output is None:
            raw_output = getattr(item, "output_schema", None)
        raw_title = getattr(item, "title", None)
        raw_icons = getattr(item, "icons", None)
        raw_meta = getattr(item, "_meta", None)
        if raw_meta is None:
            raw_meta = getattr(item, "meta", None)

    description = str(raw_desc) if raw_desc is not None else ""
    schema = (
        copy.deepcopy(dict(raw_schema)) if isinstance(raw_schema, Mapping) else {"type": "object", "properties": {}}
    )
    annotations = (
        copy.deepcopy(dict(raw_annotations)) if isinstance(raw_annotations, Mapping) and raw_annotations else None
    )
    output_schema = (
        unwrap_root_object_schema(dict(raw_output)) if isinstance(raw_output, Mapping) and raw_output else None
    )
    return (
        name,
        description,
        schema,
        annotations,
        output_schema,
        clean_title(raw_title),
        clean_icons(raw_icons),
        clean_meta(raw_meta),
    )


def _is_tool_handler(handler: BaseRouteHandler, opt_keys: "MCPOptKeys") -> bool:
    """Return whether `handler` represents an MCP tool route rather than a resource or prompt."""
    raw_opt: Any = getattr(handler, "opt", None)
    opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    if bool(opt.get("_mcp_synthesized_tool")) or bool(opt.get(opt_keys.tool)):
        return True
    fn = get_handler_function(handler)
    meta = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool")
    return isinstance(meta, Mapping) and meta.get("type") == "tool"


def _resolve_dynamic_tool_name(handler: BaseRouteHandler, opt_keys: "MCPOptKeys") -> str | None:
    """Resolve the logical MCP tool name for a dynamic `BaseRouteHandler`."""
    raw_opt: Any = getattr(handler, "opt", None)
    opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    fn = get_handler_function(handler)
    opt_val: Any = opt.get(opt_keys.tool)
    resolved: str | None = None
    if opt_val is True:
        fn_name = getattr(fn, "__name__", None)
        resolved = fn_name.removeprefix("_tool_endpoint_") if isinstance(fn_name, str) and fn_name else None
    elif isinstance(opt_val, str) and opt_val:
        resolved = opt_val
    elif isinstance(opt_val, Mapping):
        mapped_name = opt_val.get("name")
        resolved = mapped_name if isinstance(mapped_name, str) and mapped_name else None

    if not resolved:
        meta = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool")
        meta_name = meta.get("name") if isinstance(meta, Mapping) else None
        resolved = meta_name if isinstance(meta_name, str) and meta_name else None
    if not resolved:
        default_opt = opt.get("mcp_tool")
        resolved = default_opt if isinstance(default_opt, str) and default_opt else None
    if not resolved:
        raw_name = getattr(fn, "__name__", None) or getattr(handler, "name", None)
        resolved = raw_name.removeprefix("_tool_endpoint_") if isinstance(raw_name, str) and raw_name else None
    return resolved or None


def _collect_skill_controller_entry(
    entry: type[SkillController] | SkillController,
    *,
    opt_keys: "MCPOptKeys",
    merged_handlers: dict[str, Any],
    skill_tools_by_name: dict[str, Tool],
) -> None:
    """Record bound skill `Tool` entries and tool-only route handlers from a `SkillController`."""
    ctrl: SkillController = entry() if isinstance(entry, type) else entry
    for skill_tool in ctrl.get_tools():
        skill_tools_by_name[skill_tool.name] = skill_tool
    for sub_handler in ctrl.get_route_handlers():
        if isinstance(sub_handler, BaseRouteHandler) and _is_tool_handler(sub_handler, opt_keys):
            sub_name = _resolve_dynamic_tool_name(sub_handler, opt_keys)
            if sub_name:
                merged_handlers[sub_name] = sub_handler


def _scan_local_tool_handlers(client: LitestarMCP) -> tuple[dict[str, Any], dict[str, Tool]]:
    """Collect tool-only dynamic handlers merged with app-discovered `LitestarMCP` tool handlers."""
    merged_handlers: dict[str, Any] = {}
    skill_tools_by_name: dict[str, Tool] = {}
    opt_keys = client.config.opt_keys
    dynamic_handlers: Any = getattr(client, "_dynamic_handlers", ())
    if isinstance(dynamic_handlers, Mapping):
        merged_handlers.update(dynamic_handlers)
    elif isinstance(dynamic_handlers, Sequence) and not isinstance(dynamic_handlers, (str, bytes)):
        for dyn_handler in dynamic_handlers:
            if isinstance(dyn_handler, Tool):
                merged_handlers[dyn_handler.name] = dyn_handler
                continue
            if (isinstance(dyn_handler, type) and issubclass(dyn_handler, SkillController)) or isinstance(
                dyn_handler, SkillController
            ):
                _collect_skill_controller_entry(
                    dyn_handler,
                    opt_keys=opt_keys,
                    merged_handlers=merged_handlers,
                    skill_tools_by_name=skill_tools_by_name,
                )
                continue
            if isinstance(dyn_handler, BaseRouteHandler) and _is_tool_handler(dyn_handler, opt_keys):
                dyn_name = _resolve_dynamic_tool_name(dyn_handler, opt_keys)
                if dyn_name:
                    merged_handlers[dyn_name] = dyn_handler
    merged_handlers.update(client.discovered_tools)
    return merged_handlers, skill_tools_by_name


def _resolve_owning_app(client: LitestarMCP, handlers: Sequence[Any]) -> Litestar | None:
    """Resolve the owning `Litestar` app from `client` or handler compatibility lookup."""
    direct = getattr(client, "_app", None)
    if isinstance(direct, Litestar):
        return direct
    candidate_groups = (
        tuple(handlers),
        tuple(client.discovered_tools.values()),
        tuple(client.discovered_resources.values()),
    )
    for group in candidate_groups:
        for handler in group:
            found = find_owning_app(handler)
            if found is not None:
                return found
    return None


def _resolve_handler_tags(handler: Any) -> set[str]:
    """Resolve effective route tags including inherited router and controller tags."""
    return resolve_handler_tags(handler)


def _build_execution_request(app: Litestar, ctx: "ToolContext | None") -> Request[Any, Any, Any] | None:
    """Build a synthetic Litestar `Request` carrying `ToolContext` identity and request-scoped DI."""
    if ctx is None:
        return None
    if isinstance(ctx.request, Request):
        return ctx.request

    dishka = ctx.dishka_container
    non_app_dishka = (
        dishka
        if dishka is not None
        and getattr(getattr(getattr(dishka, "registry", None), "scope", None), "name", "") != "APP"
        else None
    )
    state: dict[str, Any] = dict(ctx.state) if ctx.state else {}
    if ctx.tenant_id is not None:
        state.setdefault("tenant_id", ctx.tenant_id)
    if ctx.roles:
        state.setdefault("roles", ctx.roles)
    if ctx.scopes:
        state.setdefault("scopes", ctx.scopes)
    if non_app_dishka is not None:
        state["dishka_container"] = non_app_dishka

    if ctx.user is None and ctx.auth is None and ctx.session_id is None and not state:
        return None

    scope = blank_http_scope(app)
    if ctx.user is not None:
        if isinstance(ctx.user, Mapping) and (ctx.roles or ctx.scopes):
            user_copy = dict(ctx.user)
            if ctx.roles and "roles" not in user_copy:
                user_copy["roles"] = list(ctx.roles)
            if ctx.scopes and "scopes" not in user_copy:
                user_copy["scopes"] = list(ctx.scopes)
            scope["user"] = user_copy
        else:
            scope["user"] = ctx.user
    if ctx.auth is not None:
        scope["auth"] = ctx.auth
    if ctx.session_id is not None:
        scope["session"] = {"session_id": ctx.session_id}
    if state:
        scope["state"] = state
    return Request(cast("Any", scope))


def _normalize_local_tool_result(result: Any, *, max_blob_bytes: int | None) -> Any:
    """Normalize `litestar_mcp.mcp.content` helpers returned by local Litestar route tools."""
    if isinstance(result, MCPInputRequiredResult):
        return result.to_result()
    if isinstance(result, (MCPBlobResource, MCPResourceLink)):
        return normalize_content_block(result, max_blob_bytes=max_blob_bytes)
    if isinstance(result, MCPToolResult):
        normalized = result.to_result(max_blob_bytes=max_blob_bytes)
        if normalized.get("isError"):
            raise MCPToolErrorResult(normalized)
        return normalized
    if isinstance(result, (list, tuple)) and any(
        isinstance(item, (MCPBlobResource, MCPResourceLink)) for item in result
    ):
        return normalize_content_blocks(result, max_blob_bytes=max_blob_bytes)
    return result


def _make_local_call(
    handler: BaseRouteHandler,
    app: Litestar,
    client: LitestarMCP,
    tool_name: str,
) -> Callable[..., Any]:
    """Build an async delegate executing an app-bound route tool through `execute_tool`."""

    async def _local_call(*, _tool_context: ToolContext | None = None, **kwargs: Any) -> Any:
        is_synthesized_json_tool = get_typed_tool_parameters(handler) is not None or bool(
            (getattr(handler, "opt", None) or {}).get("_mcp_raw_tool_args")
        )
        if is_synthesized_json_tool and (errors := _validate_tool_arguments(handler, kwargs)):
            raise MCPToolErrorResult({"error": "Invalid tool arguments", "errors": errors}, status_code=400)
        request = _build_execution_request(app, _tool_context)
        result = await execute_tool(
            handler,
            app,
            kwargs,
            request=request,
            config=client.config,
            tool_name=tool_name,
            mcp_context=_tool_context.mcp_context if _tool_context is not None else None,
        )
        return _normalize_local_tool_result(result, max_blob_bytes=client.config.max_blob_bytes)

    return _local_call


def _convert_local_handler(
    tool_name: str,
    handler: Any,
    *,
    client: LitestarMCP,
    app: Litestar | None,
    skill_tools_by_name: Mapping[str, Tool],
    include_app_only: bool,
    include_output_schema: bool,
    max_output_schema_chars: int,
) -> Tool | None:
    """Convert one local `LitestarMCP` handler into a callable `Tool`, or `None` when filtered out."""
    if not should_include_handler(tool_name, _resolve_handler_tags(handler), client.config):
        return None
    if isinstance(handler, Tool):
        return (
            _tool_with_filtered_output_schema(
                handler,
                include_output_schema=include_output_schema,
                max_output_schema_chars=max_output_schema_chars,
            )
            if is_model_visible_tool_meta(handler.meta, include_app_only=include_app_only)
            else None
        )
    if not isinstance(handler, BaseRouteHandler):
        return None

    handler_fn = get_handler_function(handler)
    opt_keys = client.config.opt_keys
    metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(handler_fn, kind="tool") or {}
    raw_opt_tool = (getattr(handler, "opt", None) or {}).get("_mcp_tool_instance")
    fallback_tool = skill_tools_by_name.get(tool_name) or (raw_opt_tool if isinstance(raw_opt_tool, Tool) else None)
    title, icons, meta = resolve_descriptor_fields(
        handler,
        kind="tool",
        opt_keys=opt_keys,
        metadata=metadata,
        fallback_source=fallback_tool,
    )
    if not is_model_visible_tool_meta(meta, include_app_only=include_app_only):
        return None

    annotations = resolve_tool_annotations(handler, metadata, client.config)
    output_schema = _filter_output_schema(
        resolve_tool_output_schema(handler, metadata, client.config),
        include_output_schema=include_output_schema,
        max_output_schema_chars=max_output_schema_chars,
    )
    description = render_description(handler, handler_fn, kind="tool", fallback_name=tool_name, opt_keys=opt_keys)

    if app is not None:
        input_schema = (
            copy.deepcopy(metadata["input_schema"])
            if "input_schema" in metadata
            else copy.deepcopy(cached_schema_for_handler(handler))
        )
        return Tool.from_schema(
            name=tool_name,
            description=description,
            parameters=input_schema,
            call=_make_local_call(handler, app, client, tool_name),
            annotations=annotations or None,
            output_schema=output_schema,
            title=title,
            icons=icons,
            meta=meta,
        )

    return (
        _tool_with_filtered_output_schema(
            fallback_tool,
            include_output_schema=include_output_schema,
            max_output_schema_chars=max_output_schema_chars,
        )
        if fallback_tool is not None
        else Tool(
            handler_fn,
            name=tool_name,
            title=title,
            description=description,
            dependencies=getattr(handler, "dependencies", None),
            output_schema=output_schema,
            annotations=annotations or None,
            icons=icons,
            meta=meta,
        )
    )


def _collect_litestar_mcp_tools(
    client: LitestarMCP,
    *,
    include_app_only: bool = False,
    include_output_schema: bool = True,
    max_output_schema_chars: int = DEFAULT_MAX_OUTPUT_SCHEMA_CHARS,
) -> list[Tool]:
    """Collect Tool instances from a LitestarMCP plugin before or after app initialization."""
    merged_handlers, skill_tools_by_name = _scan_local_tool_handlers(client)
    app = _resolve_owning_app(client, list(merged_handlers.values()))
    converted: list[Tool] = []
    for tool_name, handler in merged_handlers.items():
        built = _convert_local_handler(
            tool_name,
            handler,
            client=client,
            app=app,
            skill_tools_by_name=skill_tools_by_name,
            include_app_only=include_app_only,
            include_output_schema=include_output_schema,
            max_output_schema_chars=max_output_schema_chars,
        )
        if built is not None:
            converted.append(built)
    return converted

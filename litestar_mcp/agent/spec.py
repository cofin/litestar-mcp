"""Provider-neutral agent specifications and multi-agent group abstractions."""

import importlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

import msgspec
from litestar.exceptions import ImproperlyConfiguredException, SerializationException

from litestar_mcp.core.context import ToolContext
from litestar_mcp.core.schema_builder import (
    type_to_json_schema,
    type_to_output_schema,
    unwrap_root_object_schema,
)
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import Tool, ToolArgumentError, ToolCall, ToolResult, tool

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from litestar_mcp.agent.models import GenerationOptions, ModelClient
    from litestar_mcp.agent.workflow import DynamicWorkflow, WorkflowNode
    from litestar_mcp.mcp.skill_controller import SkillController

__all__ = (
    "FINISH_TASK_TOOL_NAME",
    "TRANSFER_TOOL_NAME",
    "Agent",
    "AgentGroup",
    "AgentMessage",
    "AgentMode",
    "ContentPart",
    "ProviderReplay",
)

TRANSFER_TOOL_NAME = "transfer_to_agent"
FINISH_TASK_TOOL_NAME = "finish_task"
AgentMode = Literal["chat", "task", "single_turn"]
_VALID_AGENT_MODES: "frozenset[str]" = frozenset({"chat", "task", "single_turn"})
_VALID_DELEGATION_MODES: "frozenset[str]" = frozenset({"handoff", "tool", "both"})
_DEFAULT_FINISH_TASK_PARAMETERS: "dict[str, Any]" = {
    "type": "object",
    "properties": {"result": {}},
    "required": ["result"],
}
_DEFAULT_AGENT_TOOL_PARAMETERS: "dict[str, Any]" = {
    "type": "object",
    "properties": {"prompt": {"type": "string"}},
    "required": ["prompt"],
}


class ProviderReplay(msgspec.Struct, frozen=True, kw_only=True):
    """Opaque response state scoped to the originating provider endpoint and model."""

    provider_key: "str"
    """Endpoint-scoped provider replay identifier."""
    model: "str"
    """Model identifier that emitted the recorded state."""
    state: "dict[str, Any]"
    """JSON-serializable provider wire state replayed on subsequent turns."""


class ContentPart(msgspec.Struct, kw_only=True):
    """Typed multimodal content part carried on an `AgentMessage`."""

    type: "Literal['text', 'bytes', 'uri']"
    """Content part discriminator (`text`, `bytes`, or `uri`)."""
    text: "str | None" = None
    """Inline text payload when `type` is `text`."""
    data: "bytes | None" = None
    """Raw binary payload when `type` is `bytes`."""
    uri: "str | None" = None
    """External resource or media URI when `type` is `uri`."""
    mime_type: "str | None" = None
    """Optional IANA media type describing `data` or `uri`."""
    filename: "str | None" = None
    """Optional original filename associated with this content part."""

    def __post_init__(self) -> "None":
        """Validate required payload fields for the declared content part type."""
        part_type: object = self.type
        if part_type == "text":
            if self.text is None:
                msg = "ContentPart with type='text' requires a non-None 'text' value"
                raise ValueError(msg)
            return
        if part_type == "bytes":
            if self.data is None:
                msg = "ContentPart with type='bytes' requires a non-None 'data' value"
                raise ValueError(msg)
            if not isinstance(self.mime_type, str) or not self.mime_type.strip():
                msg = "ContentPart with type='bytes' requires a non-empty 'mime_type'"
                raise ValueError(msg)
            return
        if part_type == "uri":
            if not isinstance(self.uri, str) or not self.uri.strip():
                msg = "ContentPart with type='uri' requires a non-empty 'uri'"
                raise ValueError(msg)
            return
        msg = f"Invalid ContentPart type {part_type!r}; expected 'text', 'bytes', or 'uri'"
        raise ValueError(msg)


class AgentMessage(msgspec.Struct, kw_only=True):
    """Provider-neutral conversation message."""

    role: "Literal['system', 'user', 'assistant', 'tool']"
    """Message author role (`system`, `user`, `assistant`, or `tool`)."""
    content: "str" = ""
    """Primary text content of the message."""
    parts: "list[ContentPart]" = msgspec.field(default_factory=list)
    """Optional ordered multimodal content parts attached to the message."""
    tool_calls: "list[ToolCall]" = msgspec.field(default_factory=list)
    """Tool invocations requested by the assistant in this message."""
    tool_results: "list[ToolResult]" = msgspec.field(default_factory=list)
    """Tool execution results returned in a `tool` role message."""
    agent_name: "str | None" = None
    """Optional name of the agent that produced or handled this message."""
    provider_replay: "ProviderReplay | None" = None
    """Optional opaque wire state for replay to the originating provider endpoint."""

    def iter_parts(self) -> "tuple[ContentPart, ...]":
        """Return normalized multimodal parts, synthesizing a text part from `content` when needed.

        When `parts` is empty and `content` is non-empty, returns a single
        `ContentPart(type="text", text=self.content)`. When `parts` contains
        only non-text parts and `content` is non-empty, prepends the text
        part before `parts`.
        """
        if not self.parts:
            return (ContentPart(type="text", text=self.content),) if self.content else ()
        if self.content and not any(part.type == "text" for part in self.parts):
            return (ContentPart(type="text", text=self.content), *self.parts)
        return tuple(self.parts)


def _is_dynamic_workflow(item: "Any") -> "bool":
    """Return whether `item` is an instance of `DynamicWorkflow` without importing workflow."""
    return any(
        getattr(base, "__module__", None) == "litestar_mcp.agent.workflow"
        and getattr(base, "__name__", None) == "DynamicWorkflow"
        for base in type(item).__mro__
    )


def _is_workflow_node(item: "Any") -> "bool":
    """Return whether `item` is an instance of `WorkflowNode` without importing workflow."""
    return any(
        getattr(base, "__module__", None) == "litestar_mcp.agent.workflow"
        and getattr(base, "__name__", None) == "WorkflowNode"
        for base in type(item).__mro__
    )


def _resolve_schema_parameters(
    schema: "type[Any] | Mapping[str, Any]",
    *,
    wrap_scalar_key: "str",
) -> "tuple[dict[str, Any], bool]":
    """Build an object-rooted JSON Schema and report whether a scalar type was wrapped."""
    if isinstance(schema, Mapping):
        unwrapped = unwrap_root_object_schema(dict(schema))
        if unwrapped.get("type") != "object":
            msg = f"Schema mapping must resolve to root type 'object', got {unwrapped.get('type')!r}"
            raise ImproperlyConfiguredException(msg)
        return unwrapped, False
    built = unwrap_root_object_schema(type_to_json_schema(schema))
    if built.get("type") == "object":
        return built, False
    return {
        "type": "object",
        "properties": {wrap_scalar_key: built},
        "required": [wrap_scalar_key],
    }, True


def _resolve_tool_output_schema(schema: "type[Any] | Mapping[str, Any] | None") -> "dict[str, Any] | None":
    """Resolve an optional tool `output_schema` mapping from a Python type or JSON Schema."""
    if schema is None:
        return None
    if isinstance(schema, Mapping):
        unwrapped = unwrap_root_object_schema(dict(schema))
        if unwrapped.get("type") != "object":
            msg = f"output_schema mapping must resolve to root type 'object', got {unwrapped.get('type')!r}"
            raise ImproperlyConfiguredException(msg)
        return unwrapped
    return type_to_output_schema(schema)


def _matches_json_type(value: "Any", expected_type: "str") -> "bool":
    """Check whether a decoded Python value matches a primitive JSON Schema type."""
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    type_map: dict[str, type[Any]] = {
        "string": str,
        "boolean": bool,
        "array": list,
        "object": dict,
        "null": type(None),
    }
    target_type = type_map.get(expected_type)
    return isinstance(value, target_type) if target_type is not None else True


def _validate_mapping_arguments(
    tool_name: "str",
    arguments: "dict[str, Any]",
    schema: "dict[str, Any]",
) -> "dict[str, Any]":
    """Validate arguments against required keys, additionalProperties, and basic JSON types."""
    required = schema.get("required")
    if isinstance(required, list):
        missing = [key for key in required if key not in arguments]
        if missing:
            msg = f"Missing required argument(s) for tool {tool_name!r}: {', '.join(str(k) for k in missing)}"
            raise ToolArgumentError(msg)

    properties = schema.get("properties")
    prop_map = properties if isinstance(properties, Mapping) else {}
    if schema.get("additionalProperties") is False:
        extra = [key for key in arguments if key not in prop_map]
        if extra:
            msg = f"Unexpected argument(s) for tool {tool_name!r}: {', '.join(sorted(extra))}"
            raise ToolArgumentError(msg)

    for key, value in arguments.items():
        prop_schema = prop_map.get(key)
        if not isinstance(prop_schema, Mapping):
            continue
        if any(composite in prop_schema for composite in ("anyOf", "oneOf", "allOf", "$ref")):
            continue
        expected_type = prop_schema.get("type")
        if isinstance(expected_type, str) and not _matches_json_type(value, expected_type):
            msg = f"Argument {key!r} for tool {tool_name!r} expected type {expected_type!r}, got {type(value).__name__}"
            raise ToolArgumentError(msg)

    return dict(arguments)


def _validate_schema_input(
    tool_name: "str",
    arguments: "dict[str, Any]",
    schema: "type[Any] | Mapping[str, Any]",
    parameters: "dict[str, Any]",
    *,
    wrap_scalar_key: "str",
    wrapped_scalar: "bool",
) -> "Any":
    """Validate tool arguments against a Python type or JSON Schema mapping."""
    if isinstance(schema, Mapping):
        return _validate_mapping_arguments(tool_name, arguments, parameters)

    if wrapped_scalar:
        if wrap_scalar_key not in arguments:
            msg = f"Missing required argument {wrap_scalar_key!r} for tool {tool_name!r}"
            raise ToolArgumentError(msg)
        extra = sorted(set(arguments.keys()) - {wrap_scalar_key})
        if extra:
            msg = f"Unexpected argument(s) for tool {tool_name!r}: {', '.join(extra)}"
            raise ToolArgumentError(msg)
        raw_target: Any = arguments[wrap_scalar_key]
    else:
        raw_target = arguments

    try:
        return msgspec.convert(raw_target, schema, strict=False)
    except (msgspec.ValidationError, msgspec.DecodeError, TypeError) as exc:
        msg = f"Failed to validate arguments for tool {tool_name!r}: {exc}"
        raise ToolArgumentError(msg) from exc


def _validate_structured_output(
    tool_name: "str",
    raw_output: "str",
    schema: "type[Any] | Mapping[str, Any]",
    resolved_schema: "dict[str, Any] | None",
) -> "Any":
    """Decode and validate an agent turn's output against a configured output schema."""
    if schema is str:
        return raw_output
    try:
        parsed = decode_json(raw_output)
    except (SerializationException, msgspec.DecodeError, ValueError) as exc:
        msg = f"Tool {tool_name!r} received invalid JSON output: {exc}"
        raise ToolArgumentError(msg) from exc

    if isinstance(schema, Mapping):
        if not isinstance(parsed, dict):
            msg = f"Tool {tool_name!r} expected JSON object output, got {type(parsed).__name__}"
            raise ToolArgumentError(msg)
        return _validate_mapping_arguments(tool_name, parsed, resolved_schema or dict(schema))

    try:
        return msgspec.convert(parsed, schema, strict=False)
    except (msgspec.ValidationError, msgspec.DecodeError, TypeError) as exc:
        msg = f"Tool {tool_name!r} output failed schema validation: {exc}"
        raise ToolArgumentError(msg) from exc


def _build_workflow_engine(workflow_mod: "Any", owner_agent: "Agent | None") -> "Any":
    """Construct a `WorkflowEngine` inheriting `owner_agent`'s model when configured."""
    if owner_agent is None or owner_agent.model is None:
        return workflow_mod.WorkflowEngine()
    runtime_mod = importlib.import_module("litestar_mcp.agent.runtime")
    default_model = None if isinstance(owner_agent.model, str) else owner_agent.model
    runtime = runtime_mod.AgentRuntime(target=owner_agent, default_model=default_model)
    return workflow_mod.WorkflowEngine(default_runtime=runtime)


def _coerce_workflow_tool(
    item: "DynamicWorkflow | WorkflowNode",
    *,
    owner_agent: "Agent | None" = None,
) -> "Tool":
    """Convert a `DynamicWorkflow` or `WorkflowNode` into a lazy-executing `Tool`."""
    if _is_dynamic_workflow(item):
        workflow_obj = cast("DynamicWorkflow", item)
        wf_name = workflow_obj.name
        wf_input_schema = workflow_obj.input_schema
        wf_output_schema = workflow_obj.output_schema
        if wf_input_schema is not None:
            parameters, wrapped_scalar = _resolve_schema_parameters(wf_input_schema, wrap_scalar_key="input")
        else:
            parameters = {"type": "object", "properties": {}, "additionalProperties": True}
            wrapped_scalar = False
        tool_output_schema = _resolve_tool_output_schema(wf_output_schema)

        async def _run_workflow(*, _tool_context: ToolContext | None = None, **kwargs: Any) -> Any:
            if wf_input_schema is not None:
                validated = _validate_schema_input(
                    wf_name,
                    kwargs,
                    wf_input_schema,
                    parameters,
                    wrap_scalar_key="input",
                    wrapped_scalar=wrapped_scalar,
                )
                if isinstance(validated, Mapping):
                    initial_state = dict(validated)
                else:
                    decoded = decode_json(encode_json(validated))
                    initial_state = dict(decoded) if isinstance(decoded, Mapping) else {"input": decoded}
            else:
                initial_state = dict(kwargs)

            workflow_mod = importlib.import_module("litestar_mcp.agent.workflow")
            engine = _build_workflow_engine(workflow_mod, owner_agent)
            ctx = await engine.execute_run(
                workflow_obj,
                initial_state=initial_state,
                tool_context=_tool_context,
            )
            return dict(ctx.state)

        return Tool.from_schema(
            name=wf_name,
            description=f"Execute workflow {wf_name!r}.",
            parameters=parameters,
            call=_run_workflow,
            output_schema=tool_output_schema,
        )

    node_obj = cast("WorkflowNode", item)
    node_name = node_obj.name
    node_tool = getattr(node_obj, "tool", None)
    args_fn = getattr(node_obj, "args_fn", None)
    input_key = getattr(node_obj, "input_key", None)
    if isinstance(node_tool, Tool) and args_fn is None and input_key is None:
        node_parameters = dict(node_tool.parameters)
    else:
        node_parameters = {"type": "object", "properties": {}, "additionalProperties": True}
    node_output_schema = _resolve_tool_output_schema(node_obj.output_schema)

    async def _run_node(*, _tool_context: ToolContext | None = None, **kwargs: Any) -> Any:
        workflow_mod = importlib.import_module("litestar_mcp.agent.workflow")
        engine = _build_workflow_engine(workflow_mod, owner_agent)
        wf = workflow_mod.DynamicWorkflow(name=node_name)
        wf.add_node(node_obj)
        state = dict(kwargs)
        if node_obj.depends_on:
            ctx = workflow_mod.WorkflowContext(
                state=state,
                node_outputs=dict(state),
                tool_context=_tool_context,
            )
            return await engine.execute_node(wf, node_name, ctx)
        ctx = await engine.execute_run(
            wf,
            initial_state=state,
            tool_context=_tool_context,
        )
        return ctx.node_outputs.get(node_name)

    return Tool.from_schema(
        name=node_name,
        description=f"Execute workflow node {node_name!r}.",
        parameters=node_parameters,
        call=_run_node,
        output_schema=node_output_schema,
    )


def _build_finish_task_tool(output_schema: "type[Any] | dict[str, Any] | None") -> "Tool":
    """Synthesize the reserved `finish_task` tool for `task`-mode agents."""
    if output_schema is None:
        parameters = dict(_DEFAULT_FINISH_TASK_PARAMETERS)
        tool_output_schema: dict[str, Any] | None = None

        async def _finish_default(**kwargs: Any) -> Any:
            if "result" not in kwargs:
                msg = f"Missing required 'result' argument for {FINISH_TASK_TOOL_NAME}"
                raise ToolArgumentError(msg)
            extra = sorted(set(kwargs.keys()) - {"result"})
            if extra:
                msg = f"Unexpected argument(s) for {FINISH_TASK_TOOL_NAME}: {', '.join(extra)}"
                raise ToolArgumentError(msg)
            return kwargs["result"]

        finish_call = _finish_default
    else:
        parameters, wrapped_scalar = _resolve_schema_parameters(output_schema, wrap_scalar_key="result")
        tool_output_schema = _resolve_tool_output_schema(output_schema)

        async def _finish_typed(**kwargs: Any) -> Any:
            return _validate_schema_input(
                FINISH_TASK_TOOL_NAME,
                kwargs,
                output_schema,
                parameters,
                wrap_scalar_key="result",
                wrapped_scalar=wrapped_scalar,
            )

        finish_call = _finish_typed

    return Tool.from_schema(
        name=FINISH_TASK_TOOL_NAME,
        description="Submit the final task result and complete execution.",
        parameters=parameters,
        call=finish_call,
        output_schema=tool_output_schema,
    )


@dataclass(slots=True)
class Agent:
    """Agent definition with instructions, tools, skills, mode, schemas, and an optional model binding."""

    name: "str"
    """Unique identifier of the agent within an application or `AgentGroup`."""
    description: "str" = ""
    """Human-readable summary of the agent's purpose and capabilities."""
    instructions: "str" = ""
    """Base system instructions guiding the agent's behavior."""
    tools: "Sequence[Tool | Callable[..., Any] | DynamicWorkflow | WorkflowNode]" = ()
    """Tools, plain callables, workflows, or workflow nodes exposed directly to the agent."""
    skills: "Sequence[SkillController | type[SkillController]]" = ()
    """`SkillController` classes or instances contributing tools and instructions."""
    model: "ModelClient | str | None" = None
    """Bound `ModelClient` instance or model identifier string."""
    mode: "AgentMode" = "chat"
    """Execution mode (`chat`, `task`, or `single_turn`)."""
    input_schema: "type[Any] | dict[str, Any] | None" = None
    """Optional input schema type or JSON Schema mapping used by `Agent.as_tool()`."""
    output_schema: "type[Any] | dict[str, Any] | None" = None
    """Optional output schema type or JSON Schema mapping enforced by `finish_task` and `Agent.as_tool()`."""
    generation_options: "GenerationOptions | None" = None
    """Optional per-agent default model generation overrides."""
    _tool_set: "tuple[Tool, ...]" = field(init=False, repr=False, default=())
    _skill_instances: "tuple[SkillController, ...]" = field(init=False, repr=False, default=())

    def __post_init__(self) -> "None":
        """Validate mode/schemas, instantiate skills once, normalize tools, and attach `finish_task` in task mode."""
        if self.mode not in _VALID_AGENT_MODES:
            msg = f"Agent {self.name!r} has invalid mode {self.mode!r}; expected one of {sorted(_VALID_AGENT_MODES)}"
            raise ImproperlyConfiguredException(msg)
        if self.input_schema is not None and isinstance(self.input_schema, Mapping):
            _resolve_schema_parameters(self.input_schema, wrap_scalar_key="input")
        if self.output_schema is not None and isinstance(self.output_schema, Mapping):
            _resolve_schema_parameters(self.output_schema, wrap_scalar_key="result")

        skill_instances: list[Any] = [s() if isinstance(s, type) else s for s in self.skills]
        self._skill_instances = tuple(skill_instances)

        own_tools: list[Tool] = []
        for item in self.tools:
            if isinstance(item, Tool):
                own_tools.append(item)
            elif _is_dynamic_workflow(item) or _is_workflow_node(item):
                own_tools.append(_coerce_workflow_tool(cast("DynamicWorkflow | WorkflowNode", item), owner_agent=self))
            elif callable(item):
                own_tools.append(tool()(item))
            else:
                msg = f"Agent {self.name!r} received unsupported tool entry {item!r}"
                raise ImproperlyConfiguredException(msg)

        all_tools: list[Tool] = list(own_tools)
        for s_inst in self._skill_instances:
            if hasattr(s_inst, "get_tools"):
                all_tools.extend(s_inst.get_tools())

        seen_names: set[str] = set()
        dupes: set[str] = set()
        for t in all_tools:
            if t.name == TRANSFER_TOOL_NAME:
                msg = f"Tool name {TRANSFER_TOOL_NAME!r} is reserved for agent transfer"
                raise ImproperlyConfiguredException(msg)
            if t.name == FINISH_TASK_TOOL_NAME:
                msg = f"Tool name {FINISH_TASK_TOOL_NAME!r} is reserved for task completion"
                raise ImproperlyConfiguredException(msg)
            if t.name in seen_names:
                dupes.add(t.name)
            seen_names.add(t.name)

        if dupes:
            msg = f"Agent {self.name!r} declares duplicate tool names: {sorted(dupes)}"
            raise ImproperlyConfiguredException(msg)

        if self.mode == "task":
            all_tools.append(_build_finish_task_tool(self.output_schema))

        self._tool_set = tuple(all_tools)

    @property
    def tool_set(self) -> "tuple[Tool, ...]":
        """Return the agent's own tools followed by skill tools and any synthesized `finish_task` tool."""
        return self._tool_set

    @property
    def skill_instances(self) -> "tuple[SkillController, ...]":
        """Return the instantiated skill controllers attached to this agent."""
        return self._skill_instances

    @property
    def combined_instructions(self) -> "str":
        """Return agent instructions joined with skill instructions by blank lines."""
        parts: list[str] = []
        if self.instructions:
            parts.append(self.instructions)
        for inst in self._skill_instances:
            if hasattr(inst, "get_instructions"):
                rules = inst.get_instructions()
                if rules:
                    parts.append(rules)
        return "\n\n".join(parts)

    def as_tool(
        self,
        *,
        name: "str | None" = None,
        description: "str | None" = None,
        input_schema: "type[Any] | dict[str, Any] | None" = None,
        output_schema: "type[Any] | dict[str, Any] | None" = None,
        model: "ModelClient | str | None" = None,
    ) -> "Tool":
        """Wrap this agent as an executable `Tool` running one `AgentRuntime` turn per call."""
        tool_name = name or self.name
        tool_description = (
            description if description is not None else (self.description or f"Delegate a task to agent {self.name!r}.")
        )
        effective_input = input_schema if input_schema is not None else self.input_schema
        effective_output = output_schema if output_schema is not None else self.output_schema

        if effective_input is None:
            parameters = dict(_DEFAULT_AGENT_TOOL_PARAMETERS)
            wrapped_scalar = False
        else:
            parameters, wrapped_scalar = _resolve_schema_parameters(effective_input, wrap_scalar_key="input")

        tool_output_schema = _resolve_tool_output_schema(effective_output)
        target_agent = (
            self
            if model is None or model is self.model
            else Agent(
                name=self.name,
                description=self.description,
                instructions=self.instructions,
                tools=self.tools,
                skills=self._skill_instances,
                model=model,
                mode=self.mode,
                input_schema=self.input_schema,
                output_schema=self.output_schema,
                generation_options=self.generation_options,
            )
        )

        async def _call_agent(*, _tool_context: ToolContext | None = None, **kwargs: Any) -> Any:
            if effective_input is None:
                prompt = kwargs.get("prompt")
                if not isinstance(prompt, str):
                    msg = f"Tool {tool_name!r} requires a string 'prompt' argument"
                    raise ToolArgumentError(msg)
                extra = sorted(set(kwargs.keys()) - {"prompt"})
                if extra:
                    msg = f"Unexpected argument(s) for tool {tool_name!r}: {', '.join(extra)}"
                    raise ToolArgumentError(msg)
                user_message = prompt
            else:
                validated_input = _validate_schema_input(
                    tool_name,
                    kwargs,
                    effective_input,
                    parameters,
                    wrap_scalar_key="input",
                    wrapped_scalar=wrapped_scalar,
                )
                user_message = encode_json(validated_input).decode("utf-8")

            runtime_mod = importlib.import_module("litestar_mcp.agent.runtime")
            runtime = runtime_mod.AgentRuntime(target=target_agent)
            request = runtime_mod.TurnRequest(
                user_message=user_message,
                context=_tool_context,
            )
            response = await runtime.run_turn(request)
            if effective_output is None:
                return response.output
            return _validate_structured_output(
                tool_name,
                response.output,
                effective_output,
                tool_output_schema,
            )

        return Tool.from_schema(
            name=tool_name,
            description=tool_description,
            parameters=parameters,
            call=_call_agent,
            output_schema=tool_output_schema,
        )


class AgentGroup:
    """Coordinator and specialist agents with handoff and/or typed tool delegation."""

    def __init__(
        self,
        coordinator: "Agent",
        specialists: "Sequence[Agent]" = (),
        delegation_mode: "Literal['handoff', 'tool', 'both']" = "handoff",
    ) -> "None":
        if delegation_mode not in _VALID_DELEGATION_MODES:
            msg = (
                f"AgentGroup has invalid delegation_mode {delegation_mode!r}; "
                f"expected one of {sorted(_VALID_DELEGATION_MODES)}"
            )
            raise ImproperlyConfiguredException(msg)

        all_agents = [coordinator, *specialists]
        names = [a.name for a in all_agents]
        if len(names) != len(set(names)):
            msg = f"Duplicate agent names in group: {names}"
            raise ImproperlyConfiguredException(msg)
        for s in specialists:
            if s is coordinator:
                msg = f"Specialist {s.name!r} cannot be the coordinator"
                raise ImproperlyConfiguredException(msg)

        self.coordinator = coordinator
        self.specialists: dict[str, Agent] = {s.name: s for s in specialists}
        self.delegation_mode: Literal["handoff", "tool", "both"] = delegation_mode
        self._transfer_tool: Tool | None = None
        self._specialist_tools: tuple[Tool, ...] = ()

        if self.specialists:
            specialist_names = tuple(self.specialists.keys())
            if delegation_mode in {"handoff", "both"}:
                target_literal = cast("Any", Literal)[specialist_names]

                def transfer_to_agent(target_agent: str, reason: str = "") -> dict[str, Any]:
                    return {
                        "status": "transferred",
                        "target_agent": target_agent,
                        "reason": reason,
                    }

                transfer_to_agent.__annotations__ = {
                    "target_agent": target_literal,
                    "reason": str,
                    "return": dict[str, Any],
                }

                self._transfer_tool = tool(
                    name=TRANSFER_TOOL_NAME,
                    description=f"Transfer control to a specialist agent. Available agents: {', '.join(specialist_names)}",
                )(transfer_to_agent)

            if delegation_mode in {"tool", "both"}:
                specialist_tools = tuple(s.as_tool() for s in specialists)
                coord_tool_names = {t.name for t in coordinator.tool_set}
                for spec_tool in specialist_tools:
                    if spec_tool.name in coord_tool_names or (
                        self._transfer_tool is not None and spec_tool.name == self._transfer_tool.name
                    ):
                        msg = f"Specialist tool name {spec_tool.name!r} collides with an existing coordinator tool"
                        raise ImproperlyConfiguredException(msg)
                self._specialist_tools = specialist_tools

    def tools_for(self, agent: "Agent") -> "tuple[Tool, ...]":
        """Return tools available to an agent in this group."""
        if agent is self.coordinator:
            extra: list[Tool] = []
            if self._transfer_tool is not None:
                extra.append(self._transfer_tool)
            if self._specialist_tools:
                extra.extend(self._specialist_tools)
            if extra:
                return (*agent.tool_set, *extra)
        return agent.tool_set

    def get_agent(self, name: "str") -> "Agent":
        """Retrieve an agent by name from coordinator or specialist roster."""
        if name == self.coordinator.name:
            return self.coordinator
        if name in self.specialists:
            return self.specialists[name]
        msg = f"Agent '{name}' not found in group"
        raise KeyError(msg)

    def resolve_transfer(self, call: "ToolCall") -> "Agent | None":
        """Resolve a tool call into an agent transfer target if applicable."""
        if call.name != TRANSFER_TOOL_NAME:
            return None
        target = call.arguments.get("target_agent")
        if isinstance(target, str) and target in self.specialists:
            return self.specialists[target]
        return None

"""Unit tests for agent specifications, groups, multimodal messages, and tool coercion."""

import importlib
import sys
from dataclasses import dataclass
from typing import Any

import msgspec
import pytest
from litestar.exceptions import ImproperlyConfiguredException

from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime, TurnRequest
from litestar_mcp.agent.spec import (
    FINISH_TASK_TOOL_NAME,
    TRANSFER_TOOL_NAME,
    Agent,
    AgentGroup,
    AgentMessage,
    ContentPart,
)
from litestar_mcp.agent.workflow import DynamicWorkflow, ToolNode, WorkflowNode
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.tools import ToolArgumentError, ToolCall, ToolResult, tool
from litestar_mcp.mcp.skill_controller import SkillController


class CountingSkill(SkillController):
    """Skill that counts how many times it was instantiated."""

    init_count = 0
    name = "counting"
    instructions = "Counting instructions."

    def __init__(self, owner: Any = None) -> None:
        """Increment class instance counter on construction."""
        super().__init__(owner)
        CountingSkill.init_count += 1

    @tool(description="Count action.")
    def do_count(self) -> int:
        """Return the current instance count."""
        return CountingSkill.init_count


class AnalyticsSkill(SkillController):
    """Analytics skill for math operations."""

    name = "analytics"
    instructions = "Always format numbers clearly."

    @tool(description="Sum two integers.")
    def add_numbers(self, a: int, b: int) -> int:
        """Add two integers together."""
        return a + b


class ReservedFinishSkill(SkillController):
    """Skill attempting to register the reserved finish_task tool name."""

    name = "reserved_finish"

    @tool(name=FINISH_TASK_TOOL_NAME)
    def finish_task(self) -> str:
        """Reserved tool implementation."""
        return "done"


class TaskReport(msgspec.Struct):
    """Structured task completion payload."""

    summary: str
    score: int


@dataclass
class ResearchQuery:
    """Typed agent input payload."""

    topic: str
    max_items: int = 3


class ResearchFindings(msgspec.Struct):
    """Typed agent output payload."""

    topic: str
    items: list[str]


class WorkflowInput(msgspec.Struct):
    """Typed workflow input payload."""

    query: str


def test_agent_message_round_trip() -> None:
    """AgentMessage converts cleanly to builtins and back."""
    call = ToolCall(name="calc", arguments={"expr": "1+1"}, call_id="c1")
    res = ToolResult(name="calc", content={"value": 2}, call_id="c1")
    msg = AgentMessage(
        role="assistant",
        content="Computed",
        tool_calls=[call],
        tool_results=[res],
        agent_name="calculator",
    )
    raw = msgspec.to_builtins(msg)
    reconstructed = msgspec.convert(raw, AgentMessage)
    assert reconstructed == msg


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"type": "text"}, "text"),
        ({"type": "text", "text": None}, "text"),
        ({"type": "bytes", "mime_type": "image/png"}, "data"),
        ({"type": "bytes", "data": b"abc"}, "mime_type"),
        ({"type": "bytes", "data": b"abc", "mime_type": "   "}, "mime_type"),
        ({"type": "uri"}, "uri"),
        ({"type": "uri", "uri": "  "}, "uri"),
        ({"type": "audio", "uri": "https://example.com/a.mp3"}, "Invalid ContentPart type"),
    ],
)
def test_content_part_validation_rejects_invalid_payloads(kwargs: dict[str, Any], match: str) -> None:
    """ContentPart enforces required payload fields per discriminator type."""
    with pytest.raises(ValueError, match=match):
        ContentPart(**kwargs)


@pytest.mark.parametrize(
    "parts",
    [
        [ContentPart(type="text", text="hello")],
        [ContentPart(type="bytes", data=b"\x89PNG\r\n", mime_type="image/png", filename="chart.png")],
        [ContentPart(type="uri", uri="https://example.com/doc.pdf", mime_type="application/pdf")],
        [
            ContentPart(type="text", text="inspect"),
            ContentPart(type="bytes", data=b"raw", mime_type="application/octet-stream"),
            ContentPart(type="uri", uri="gs://bucket/object.png", mime_type="image/png"),
        ],
    ],
)
def test_agent_message_multimodal_parts_round_trip(parts: list[ContentPart]) -> None:
    """AgentMessage with multimodal ContentPart entries round-trips through builtins and JSON."""
    msg = AgentMessage(role="user", content="prompt", parts=parts, agent_name="vision")
    raw = msgspec.to_builtins(msg)
    reconstructed = msgspec.convert(raw, AgentMessage)
    assert reconstructed == msg

    decoded = decode_json(encode_json(msg), target_type=AgentMessage)
    assert decoded == msg


@pytest.mark.parametrize(
    ("content", "parts", "expected"),
    [
        ("", [], ()),
        ("hello", [], (ContentPart(type="text", text="hello"),)),
        (
            "",
            [ContentPart(type="uri", uri="https://example.com/a.png", mime_type="image/png")],
            (ContentPart(type="uri", uri="https://example.com/a.png", mime_type="image/png"),),
        ),
        (
            "describe",
            [ContentPart(type="bytes", data=b"img", mime_type="image/png")],
            (
                ContentPart(type="text", text="describe"),
                ContentPart(type="bytes", data=b"img", mime_type="image/png"),
            ),
        ),
        (
            "ignored duplicate",
            [
                ContentPart(type="text", text="explicit"),
                ContentPart(type="uri", uri="https://example.com/b.png"),
            ],
            (
                ContentPart(type="text", text="explicit"),
                ContentPart(type="uri", uri="https://example.com/b.png"),
            ),
        ),
    ],
)
def test_agent_message_iter_parts(
    content: str,
    parts: list[ContentPart],
    expected: tuple[ContentPart, ...],
) -> None:
    """AgentMessage.iter_parts normalizes text content and multimodal parts consistently."""
    msg = AgentMessage(role="user", content=content, parts=parts)
    assert msg.iter_parts() == expected


def test_stateful_skill_instance_reused() -> None:
    """Agent instantiates skill classes once during initialization."""
    CountingSkill.init_count = 0
    agent = Agent(
        name="worker",
        instructions="Work hard.",
        skills=[CountingSkill],
    )
    assert CountingSkill.init_count == 1
    assert len(agent.tool_set) == 1
    assert agent.tool_set[0].name == "do_count"
    _ = agent.tool_set
    _ = agent.combined_instructions
    assert CountingSkill.init_count == 1
    assert "Counting instructions." in agent.combined_instructions


def test_duplicate_tool_names_rejected() -> None:
    """Agent rejects duplicate tool names across tools and skills."""

    @tool(name="duplicate_tool")
    def tool_one() -> str:
        """First implementation."""
        return "one"

    @tool(name="duplicate_tool")
    def tool_two() -> str:
        """Second implementation."""
        return "two"

    with pytest.raises(ImproperlyConfiguredException, match="duplicate tool names"):
        Agent(name="broken", tools=[tool_one, tool_two])


def test_transfer_tool_name_reserved() -> None:
    """Agent rejects tool named transfer_to_agent."""

    @tool(name=TRANSFER_TOOL_NAME)
    def custom_transfer() -> str:
        """Reserved tool implementation."""
        return "transferred"

    with pytest.raises(ImproperlyConfiguredException, match="reserved"):
        Agent(name="reserved_worker", tools=[custom_transfer])


@pytest.mark.parametrize("mode", ["chat", "task", "single_turn"])
def test_finish_task_tool_name_reserved_in_tools_and_skills(mode: Any) -> None:
    """Agent rejects user tools or skills named finish_task in every mode."""

    @tool(name=FINISH_TASK_TOOL_NAME)
    def custom_finish() -> str:
        """Reserved tool implementation."""
        return "finished"

    with pytest.raises(ImproperlyConfiguredException, match="reserved"):
        Agent(name="reserved_finish_tool", mode=mode, tools=[custom_finish])

    with pytest.raises(ImproperlyConfiguredException, match="reserved"):
        Agent(name="reserved_finish_skill", mode=mode, skills=[ReservedFinishSkill])


@pytest.mark.parametrize("bad_mode", ["stream", "workflow", ""])
def test_agent_rejects_invalid_mode(bad_mode: Any) -> None:
    """Agent validates mode against chat, task, and single_turn."""
    with pytest.raises(ImproperlyConfiguredException, match="invalid mode"):
        Agent(name="bad_mode_agent", mode=bad_mode)


@pytest.mark.parametrize("mode", ["chat", "single_turn"])
def test_non_task_modes_do_not_attach_finish_task(mode: Any) -> None:
    """Only task mode synthesizes and attaches finish_task."""
    agent = Agent(name="non_task", mode=mode)
    assert [t.name for t in agent.tool_set] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("output_schema", "valid_args", "expected_result", "invalid_args"),
    [
        (None, {"result": "done"}, "done", {}),
        (
            TaskReport,
            {"summary": "complete", "score": 95},
            {"summary": "complete", "score": 95},
            {"summary": "complete", "score": "not-an-int"},
        ),
        (
            {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]},
            {"status": "ok"},
            {"status": "ok"},
            {},
        ),
        (
            str,
            {"result": "plain answer"},
            "plain answer",
            {"result": 123},
        ),
    ],
)
async def test_task_mode_finish_task_schema_and_validation(
    output_schema: Any,
    valid_args: dict[str, Any],
    expected_result: Any,
    invalid_args: dict[str, Any],
) -> None:
    """Agent in task mode attaches finish_task and validates arguments against output_schema."""
    agent = Agent(name="task_worker", mode="task", output_schema=output_schema)
    tool_names = [t.name for t in agent.tool_set]
    assert tool_names == [FINISH_TASK_TOOL_NAME]

    finish_tool = agent.tool_set[0]
    assert finish_tool.parameters["type"] == "object"
    result = await finish_tool.execute(valid_args)
    assert result == expected_result

    with pytest.raises(ToolArgumentError):
        await finish_tool.execute(invalid_args)


@pytest.mark.anyio
async def test_agent_as_tool_default_prompt_and_model_override() -> None:
    """Agent.as_tool() exposes prompt: str by default and forwards model overrides."""
    mock_model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Processed prompt response.")]],
    )
    specialist = Agent(name="summarizer", description="Summarize text.", instructions="Be concise.")
    agent_tool = specialist.as_tool(name="run_summarizer", model=mock_model)

    assert agent_tool.name == "run_summarizer"
    assert agent_tool.description == "Summarize text."
    assert agent_tool.parameters == {
        "type": "object",
        "properties": {"prompt": {"type": "string"}},
        "required": ["prompt"],
    }

    output = await agent_tool.execute({"prompt": "Summarize Litestar."})
    assert output == "Processed prompt response."
    assert mock_model.call_history[0]["messages"][-1].content == "Summarize Litestar."

    with pytest.raises(ToolArgumentError):
        await agent_tool.execute({"wrong_key": "value"})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("input_schema", "output_schema", "call_args", "model_text", "expected_output", "bad_args"),
    [
        (
            ResearchQuery,
            ResearchFindings,
            {"topic": "mcp", "max_items": 2},
            '{"topic": "mcp", "items": ["tools", "resources"]}',
            {"topic": "mcp", "items": ["tools", "resources"]},
            {"topic": 42},
        ),
        (
            {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"],
            },
            {"query": "agents"},
            '{"count": 3}',
            {"count": 3},
            {"query": "agents", "unexpected": True},
        ),
    ],
)
async def test_agent_as_tool_typed_input_and_output_validation(
    input_schema: Any,
    output_schema: Any,
    call_args: dict[str, Any],
    model_text: str,
    expected_output: dict[str, Any],
    bad_args: dict[str, Any],
) -> None:
    """Agent.as_tool() validates structured inputs, sends canonical JSON, and validates outputs."""
    mock_model = MockModelClient(responses=[[ModelDelta(event_type="delta", text=model_text)]])
    agent = Agent(
        name="researcher",
        input_schema=input_schema,
        output_schema=output_schema,
        model=mock_model,
    )
    agent_tool = agent.as_tool()
    assert agent_tool.output_schema is not None
    assert agent_tool.output_schema["type"] == "object"

    result = await agent_tool.execute(call_args)
    assert result == expected_output

    sent_payload = decode_json(mock_model.call_history[0]["messages"][-1].content)
    assert sent_payload == call_args

    with pytest.raises(ToolArgumentError):
        await agent_tool.execute(bad_args)


@pytest.mark.anyio
async def test_agent_as_tool_rejects_invalid_structured_output() -> None:
    """Agent.as_tool() raises ToolArgumentError when model output violates output_schema."""
    mock_model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="not valid json")]])
    agent = Agent(name="bad_output_agent", output_schema=ResearchFindings, model=mock_model)
    agent_tool = agent.as_tool()

    with pytest.raises(ToolArgumentError, match="invalid JSON output"):
        await agent_tool.execute({"prompt": "Run"})


@pytest.mark.anyio
async def test_agent_tools_accept_dynamic_workflow_and_workflow_node() -> None:
    """Agent coerces DynamicWorkflow and WorkflowNode entries into executable tools."""
    workflow = DynamicWorkflow(name="echo_pipeline", input_schema=WorkflowInput)
    workflow.add_node("upper", handler=lambda ctx: str(ctx.get("query", "")).upper())

    standalone_node = WorkflowNode(
        name="double_node",
        handler=lambda ctx: int(ctx.get("value", 0)) * 2,
    )

    @tool(name="ping_tool")
    def ping(label: str) -> str:
        """Return formatted ping."""
        return f"pong:{label}"

    tool_node = ToolNode(name="ping_step", tool=ping)

    agent = Agent(
        name="orchestrator",
        tools=[workflow, standalone_node, tool_node],
    )
    tools_by_name = {t.name: t for t in agent.tool_set}
    assert set(tools_by_name) == {"echo_pipeline", "double_node", "ping_step"}

    wf_result = await tools_by_name["echo_pipeline"].execute({"query": "litestar"})
    assert wf_result["upper"] == "LITESTAR"

    node_result = await tools_by_name["double_node"].execute({"value": 21})
    assert node_result == 42

    tool_node_result = await tools_by_name["ping_step"].execute({"label": "mcp"})
    assert tool_node_result == "pong:mcp"

    with pytest.raises(ToolArgumentError):
        await tools_by_name["echo_pipeline"].execute({"missing_query": 1})


def test_agent_tools_reject_duplicate_workflow_names() -> None:
    """Agent rejects duplicate names between workflow tools and other tools."""
    wf = DynamicWorkflow(name="shared_name")
    wf.add_node("step", handler=lambda _ctx: "ok")
    node = WorkflowNode(name="shared_name", handler=lambda _ctx: "ok")

    with pytest.raises(ImproperlyConfiguredException, match="duplicate tool names"):
        Agent(name="dup_wf_agent", tools=[wf, node])


def test_spec_module_keeps_runtime_workflow_and_models_lazy() -> None:
    """Importing litestar_mcp.agent.spec does not import runtime, workflow, or models."""
    targets = (
        "litestar_mcp.agent.spec",
        "litestar_mcp.agent.runtime",
        "litestar_mcp.agent.workflow",
        "litestar_mcp.agent.models",
    )
    saved_modules = {name: sys.modules[name] for name in list(sys.modules) if name in targets}
    for name in saved_modules:
        sys.modules.pop(name, None)

    try:
        spec_mod = importlib.import_module("litestar_mcp.agent.spec")
        spec_mod.Agent(name="plain", mode="task")
        assert "litestar_mcp.agent.runtime" not in sys.modules
        assert "litestar_mcp.agent.workflow" not in sys.modules
        assert "litestar_mcp.agent.models" not in sys.modules
    finally:
        for name in targets:
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


def test_agent_group_does_not_mutate_shared_coordinator() -> None:
    """Shared coordinator agent tools are never mutated by AgentGroup."""
    coordinator = Agent(name="coordinator", instructions="Route requests.")
    specialist_a = Agent(name="spec_a", instructions="Spec A.")
    specialist_b = Agent(name="spec_b", instructions="Spec B.")

    group_1 = AgentGroup(coordinator=coordinator, specialists=[specialist_a])
    group_2 = AgentGroup(coordinator=coordinator, specialists=[specialist_b])

    assert len(coordinator.tools) == 0
    assert len(coordinator.tool_set) == 0

    g1_tools = group_1.tools_for(coordinator)
    g2_tools = group_2.tools_for(coordinator)
    assert len(g1_tools) == 1
    assert len(g2_tools) == 1
    assert g1_tools[0].name == TRANSFER_TOOL_NAME
    assert g2_tools[0].name == TRANSFER_TOOL_NAME

    g1_schema = g1_tools[0].input_schema
    g2_schema = g2_tools[0].input_schema
    assert g1_schema["properties"]["target_agent"]["enum"] == ["spec_a"]
    assert g2_schema["properties"]["target_agent"]["enum"] == ["spec_b"]


@pytest.mark.parametrize("bad_mode", ["delegate", "invalid", ""])
def test_agent_group_rejects_invalid_delegation_mode(bad_mode: Any) -> None:
    """AgentGroup validates delegation_mode against handoff, tool, and both."""
    coordinator = Agent(name="coord")
    with pytest.raises(ImproperlyConfiguredException, match="delegation_mode"):
        AgentGroup(coordinator=coordinator, delegation_mode=bad_mode)


@pytest.mark.parametrize(
    ("delegation_mode", "expected_tool_names"),
    [
        ("handoff", [TRANSFER_TOOL_NAME]),
        ("tool", ["researcher", "writer"]),
        ("both", [TRANSFER_TOOL_NAME, "researcher", "writer"]),
    ],
)
def test_agent_group_delegation_modes_expose_expected_tools(
    delegation_mode: Any,
    expected_tool_names: list[str],
) -> None:
    """AgentGroup exposes handoff, typed specialist tools, or both on coordinator."""
    coordinator = Agent(name="coordinator")
    researcher = Agent(name="researcher", input_schema=ResearchQuery, output_schema=ResearchFindings)
    writer = Agent(name="writer")
    group = AgentGroup(coordinator=coordinator, specialists=[researcher, writer], delegation_mode=delegation_mode)

    coord_tools = group.tools_for(coordinator)
    assert [t.name for t in coord_tools] == expected_tool_names
    assert group.tools_for(researcher) == researcher.tool_set


@pytest.mark.anyio
async def test_agent_group_tool_delegation_executes_typed_specialist() -> None:
    """Coordinator in tool delegation mode invokes specialist.as_tool() end-to-end."""
    coordinator_model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="math_specialist",
                    call_id="call_spec",
                    arguments={"topic": "primes", "max_items": 2},
                ),
            ],
            [
                ModelDelta(event_type="delta", text="Specialist returned findings."),
            ],
        ],
    )
    specialist_model = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text='{"topic": "primes", "items": ["2", "3"]}'),
            ],
        ],
    )

    coordinator = Agent(name="coordinator", model=coordinator_model)
    specialist = Agent(
        name="math_specialist",
        input_schema=ResearchQuery,
        output_schema=ResearchFindings,
        model=specialist_model,
    )
    group = AgentGroup(coordinator=coordinator, specialists=[specialist], delegation_mode="tool")
    runtime = AgentRuntime(target=group)

    result = await runtime.run_turn(TurnRequest(user_message="Find two primes."))
    assert result.content == "Specialist returned findings."
    assert result.agent_name == "coordinator"
    assert len(specialist_model.call_history) == 1
    assert decode_json(specialist_model.call_history[0]["messages"][-1].content) == {
        "topic": "primes",
        "max_items": 2,
    }


def test_agent_group_tool_mode_rejects_coordinator_tool_name_collision() -> None:
    """AgentGroup rejects specialist tool names colliding with coordinator tools."""

    @tool(name="worker")
    def coord_worker() -> str:
        """Coordinator tool colliding with specialist name."""
        return "coord"

    coordinator = Agent(name="coordinator", tools=[coord_worker])
    specialist = Agent(name="worker")

    with pytest.raises(ImproperlyConfiguredException, match="collides"):
        AgentGroup(coordinator=coordinator, specialists=[specialist], delegation_mode="tool")


@pytest.mark.anyio
async def test_transfer_tool_rejects_unknown_target() -> None:
    """Group transfer tool validates target agent parameter via schema."""
    coordinator = Agent(name="coordinator")
    specialist = Agent(name="specialist")
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])

    transfer_tool = group.tools_for(coordinator)[0]
    with pytest.raises(ToolArgumentError):
        await transfer_tool.execute({"target_agent": "unknown_target"})


def test_resolve_transfer_returns_specialist() -> None:
    """Group resolve_transfer returns target specialist agent or None."""
    coordinator = Agent(name="coordinator")
    specialist = Agent(name="specialist")
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])

    valid_call = ToolCall(
        name=TRANSFER_TOOL_NAME,
        arguments={"target_agent": "specialist"},
        call_id="c1",
    )
    assert group.resolve_transfer(valid_call) is specialist

    unknown_call = ToolCall(
        name=TRANSFER_TOOL_NAME,
        arguments={"target_agent": "missing"},
        call_id="c2",
    )
    assert group.resolve_transfer(unknown_call) is None

    other_call = ToolCall(name="other_tool", arguments={}, call_id="c3")
    assert group.resolve_transfer(other_call) is None


def test_group_rejects_duplicate_agent_names() -> None:
    """AgentGroup rejects non-unique agent names or coordinator in specialists."""
    coordinator = Agent(name="worker")
    specialist = Agent(name="worker")
    with pytest.raises(ImproperlyConfiguredException):
        AgentGroup(coordinator=coordinator, specialists=[specialist])

    coord_unique = Agent(name="coord")
    spec_a = Agent(name="helper")
    spec_b = Agent(name="helper")
    with pytest.raises(ImproperlyConfiguredException):
        AgentGroup(coordinator=coord_unique, specialists=[spec_a, spec_b])


@pytest.mark.anyio
async def test_agent_group_heterogeneous_multi_model_dispatch() -> None:
    """AgentGroup dispatches to specialist with distinct model client."""
    coordinator_model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="transfer_to_agent",
                    call_id="call_transfer",
                    arguments={"target_agent": "math_specialist", "reason": "Requires addition"},
                ),
            ],
        ],
    )
    specialist_model = MockModelClient(
        responses=[
            [
                ModelDelta(
                    event_type="tool_call",
                    tool_name="add_numbers",
                    call_id="call_add",
                    arguments={"a": 10, "b": 32},
                ),
            ],
            [
                ModelDelta(event_type="delta", text="The sum is 42."),
            ],
        ],
    )

    coordinator = Agent(
        name="triage_coordinator",
        instructions="Triage user questions.",
        model=coordinator_model,
    )
    specialist = Agent(
        name="math_specialist",
        instructions="Compute math accurately.",
        skills=[AnalyticsSkill()],
        model=specialist_model,
    )
    group = AgentGroup(coordinator=coordinator, specialists=[specialist])
    runtime = AgentRuntime(target=group)

    result = await runtime.run_turn(
        TurnRequest(
            session_id="hetero_session",
            turn_id="turn_1",
            user_message="What is 10 + 32?",
        ),
    )

    assert result.content == "The sum is 42."
    assert result.agent_name == "math_specialist"
    assert len(coordinator_model.call_history) == 1
    assert len(specialist_model.call_history) == 2
    assert "Always format numbers clearly." in specialist_model.call_history[0]["system_instruction"]
    assert any(isinstance(m, AgentMessage) and m.role == "user" for m in result.messages)

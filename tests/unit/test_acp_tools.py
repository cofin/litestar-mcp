"""Unit tests for ACP client tool synthesis, mcpServers policy, slash commands, and permission bridge."""

from collections.abc import Sequence
from typing import Any

import pytest

from litestar_mcp.acp.config import ACPMCPServerPolicy
from litestar_mcp.acp.models import (
    ACPError,
    AvailableCommand,
    ClientCapabilities,
    FileSystemCapabilities,
    MCPServerSpec,
)
from litestar_mcp.acp.tools import (
    build_approval_handler,
    build_available_commands,
    synthesize_client_tools,
    validate_mcp_servers,
)
from litestar_mcp.agent.spec import TRANSFER_TOOL_NAME
from litestar_mcp.core.jsonrpc import INVALID_PARAMS
from litestar_mcp.core.tools import Tool, ToolCall, execute_tool_calls
from litestar_mcp.mcp.registry import PromptRegistration
from litestar_mcp.mcp.skills import Skill, SkillCatalog, SkillFile


class FakeACPPeer:
    """In-memory ACPPeer recording outbound requests and returning scripted responses."""

    def __init__(self, responses: list[Any] | None = None, *, error: Exception | None = None) -> None:
        self.requests: list[tuple[str, Any]] = []
        self.notifications: list[tuple[str, Any]] = []
        self._responses = list(responses or [])
        self._error = error

    async def send_notification(self, method: str, params: Any = None) -> None:
        """Record an outbound JSON-RPC notification."""
        self.notifications.append((method, params))

    async def send_request(
        self,
        method: str,
        params: Any = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Record an outbound JSON-RPC request and return the next scripted response."""
        del timeout
        self.requests.append((method, params))
        if self._error is not None:
            raise self._error
        if self._responses:
            return self._responses.pop(0)
        return {"ok": True}


class InMemorySkillSource:
    """Minimal SkillSource returning a fixed sequence of in-memory skills."""

    def __init__(self, skills: Sequence[Skill]) -> None:
        self._skills = tuple(skills)

    async def list_skills(self, request: Any, /) -> tuple[Skill, ...]:
        """Return all configured skills."""
        del request
        return self._skills

    async def get_skill(self, request: Any, name: str, /) -> Skill | None:
        """Return a skill by name if present."""
        del request
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    async def read_file(self, request: Any, skill: Skill, file: SkillFile, /) -> bytes:
        """Return inline bytes for a skill file."""
        del request, skill
        return file.content or b""


def test_validate_mcp_servers_allows_empty_sequence_by_default() -> None:
    validate_mcp_servers((), ACPMCPServerPolicy())


@pytest.mark.parametrize(
    "spec",
    [
        MCPServerSpec(name="local-stdio", type="stdio", command="uvx", args=["mcp-server"]),
        MCPServerSpec(name="remote-http", type="http", url="https://mcp.example.com/rpc"),
        MCPServerSpec(name="remote-sse", type="sse", url="https://mcp.example.com/sse"),
    ],
)
def test_validate_mcp_servers_default_policy_fails_closed(spec: MCPServerSpec) -> None:
    with pytest.raises(ACPError) as exc_info:
        validate_mcp_servers([spec], ACPMCPServerPolicy())
    assert exc_info.value.code == INVALID_PARAMS


@pytest.mark.parametrize(
    ("policy", "spec", "should_allow"),
    [
        (
            ACPMCPServerPolicy(allow_stdio=True),
            MCPServerSpec(name="local-stdio", type="stdio", command="python"),
            True,
        ),
        (
            ACPMCPServerPolicy(allow_stdio=True),
            MCPServerSpec(name="remote-http", type="http", url="https://mcp.example.com/rpc"),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=()),
            MCPServerSpec(name="remote-http", type="http", url="https://mcp.example.com/rpc"),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="remote-http", type="http", url="https://MCP.Example.COM:8443/rpc"),
            True,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="remote-sse", type="sse", url="http://mcp.example.com/sse"),
            True,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="disallowed-host", type="http", url="https://evil.example.com/rpc"),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="prefix-spoof", type="http", url="https://mcp.example.com.evil.com/rpc"),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="bad-scheme", type="http", url="ftp://mcp.example.com/rpc"),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="missing-url", type="http", url=None),
            False,
        ),
        (
            ACPMCPServerPolicy(allow_http=True, allowed_hosts=("mcp.example.com",)),
            MCPServerSpec(name="missing-host", type="http", url="https:///no-host"),
            False,
        ),
    ],
)
def test_validate_mcp_servers_opt_in_policies(
    policy: ACPMCPServerPolicy,
    spec: MCPServerSpec,
    should_allow: bool,
) -> None:
    if should_allow:
        validate_mcp_servers([spec], policy)
    else:
        with pytest.raises(ACPError) as exc_info:
            validate_mcp_servers([spec], policy)
        assert exc_info.value.code == INVALID_PARAMS


@pytest.mark.parametrize(
    ("capabilities", "expected_names"),
    [
        (ClientCapabilities(), ()),
        (
            ClientCapabilities(fs=FileSystemCapabilities(read_text_file=True, write_text_file=False)),
            ("acp_fs_read_text_file",),
        ),
        (
            ClientCapabilities(fs=FileSystemCapabilities(read_text_file=True, write_text_file=True)),
            ("acp_fs_read_text_file", "acp_fs_write_text_file"),
        ),
        (
            ClientCapabilities(terminal=True),
            (
                "acp_terminal_create",
                "acp_terminal_output",
                "acp_terminal_wait_for_exit",
                "acp_terminal_kill",
                "acp_terminal_release",
            ),
        ),
        (
            ClientCapabilities(
                fs=FileSystemCapabilities(read_text_file=True, write_text_file=True),
                terminal=True,
            ),
            (
                "acp_fs_read_text_file",
                "acp_fs_write_text_file",
                "acp_terminal_create",
                "acp_terminal_output",
                "acp_terminal_wait_for_exit",
                "acp_terminal_kill",
                "acp_terminal_release",
            ),
        ),
    ],
)
def test_synthesize_client_tools_capability_matrix(
    capabilities: ClientCapabilities,
    expected_names: tuple[str, ...],
) -> None:
    peer = FakeACPPeer()
    tools = synthesize_client_tools(peer, "sess-1", capabilities)
    assert tuple(tool.name for tool in tools) == expected_names
    by_name = {tool.name: tool for tool in tools}
    if "acp_fs_read_text_file" in by_name:
        assert by_name["acp_fs_read_text_file"].annotations.get("readOnlyHint") is True
    if "acp_fs_write_text_file" in by_name:
        assert by_name["acp_fs_write_text_file"].annotations.get("destructiveHint") is True
    if "acp_terminal_create" in by_name:
        assert by_name["acp_terminal_create"].annotations.get("destructiveHint") is True
    if "acp_terminal_kill" in by_name:
        assert by_name["acp_terminal_kill"].annotations.get("destructiveHint") is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_method", "expected_params"),
    [
        (
            "acp_fs_read_text_file",
            {"path": "README.md", "line": 1, "limit": 20},
            "fs/read_text_file",
            {"sessionId": "sess-42", "path": "README.md", "line": 1, "limit": 20},
        ),
        (
            "acp_fs_read_text_file",
            {"path": "README.md"},
            "fs/read_text_file",
            {"sessionId": "sess-42", "path": "README.md"},
        ),
        (
            "acp_fs_write_text_file",
            {"path": "notes.txt", "content": "hello"},
            "fs/write_text_file",
            {"sessionId": "sess-42", "path": "notes.txt", "content": "hello"},
        ),
        (
            "acp_terminal_create",
            {"command": "pytest", "args": ["-q"], "cwd": "/repo", "output_byte_limit": 4096},
            "terminal/create",
            {
                "sessionId": "sess-42",
                "command": "pytest",
                "args": ["-q"],
                "cwd": "/repo",
                "outputByteLimit": 4096,
            },
        ),
        (
            "acp_terminal_output",
            {"terminal_id": "term-1"},
            "terminal/output",
            {"sessionId": "sess-42", "terminalId": "term-1"},
        ),
        (
            "acp_terminal_wait_for_exit",
            {"terminal_id": "term-1"},
            "terminal/wait_for_exit",
            {"sessionId": "sess-42", "terminalId": "term-1"},
        ),
        (
            "acp_terminal_kill",
            {"terminal_id": "term-1"},
            "terminal/kill",
            {"sessionId": "sess-42", "terminalId": "term-1"},
        ),
        (
            "acp_terminal_release",
            {"terminal_id": "term-1"},
            "terminal/release",
            {"sessionId": "sess-42", "terminalId": "term-1"},
        ),
    ],
)
async def test_synthesize_client_tools_dispatches_outbound_rpcs(
    tool_name: str,
    arguments: dict[str, Any],
    expected_method: str,
    expected_params: dict[str, Any],
) -> None:
    peer = FakeACPPeer(responses=[{"status": "done"}])
    capabilities = ClientCapabilities(
        fs=FileSystemCapabilities(read_text_file=True, write_text_file=True),
        terminal=True,
    )
    tools = synthesize_client_tools(peer, "sess-42", capabilities)
    tools_map = {tool.name: tool for tool in tools}

    results = await execute_tool_calls(
        [ToolCall(call_id="call-1", name=tool_name, arguments=arguments)],
        tools_map,
    )

    assert len(results) == 1
    assert results[0].is_error is False
    assert results[0].content == {"status": "done"}
    assert peer.requests == [(expected_method, expected_params)]


@pytest.mark.anyio
async def test_build_available_commands_handles_empty_sources() -> None:
    assert await build_available_commands() == []


@pytest.mark.anyio
async def test_build_available_commands_projects_skills_and_prompts_sorted_and_deduplicated() -> None:
    skill_alpha = Skill(
        name="alpha-skill",
        description="Analyze code quality",
        uri="skill://alpha-skill/SKILL.md",
        frontmatter={"name": "alpha-skill", "description": "Analyze code quality"},
        files=(SkillFile.from_content("alpha-skill", "SKILL.md", "# Alpha"),),
    )
    skill_shared = Skill(
        name="review",
        description="Skill review description",
        uri="skill://review/SKILL.md",
        frontmatter={"name": "review", "description": "Skill review description"},
        files=(SkillFile.from_content("review", "SKILL.md", "# Review"),),
    )
    catalog = SkillCatalog(sources=[InMemorySkillSource([skill_shared, skill_alpha])])

    def review_prompt(target: str, focus: str = "all") -> str:
        return f"Review {target} focusing on {focus}"

    prompts: dict[str, Any] = {
        "review": PromptRegistration(
            name="review",
            fn=review_prompt,
            description="Review a pull request",
            arguments=[
                {"name": "target", "required": True},
                {"name": "focus", "required": False},
            ],
        ),
        "zeta": {
            "description": "Summarize the workspace",
            "arguments": [],
        },
    }

    commands = await build_available_commands(skill_catalog=catalog, prompts=prompts)

    assert commands == [
        AvailableCommand(name="alpha-skill", description="Analyze code quality"),
        AvailableCommand(
            name="review",
            description="Review a pull request",
            input={"hint": "<target> [focus]"},
        ),
        AvailableCommand(name="zeta", description="Summarize the workspace"),
    ]


@pytest.mark.anyio
async def test_build_approval_handler_auto_approves_read_only_tools() -> None:
    peer = FakeACPPeer()
    handler = build_approval_handler(peer, "sess-1")

    async def read_data(path: str) -> str:
        return path

    tool = Tool(read_data, name="read_data", read_only=True)
    decision = await handler(tool, ToolCall(call_id="c1", name="read_data", arguments={"path": "a.txt"}))

    assert decision == "approve"
    assert peer.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("allow_persistent", "outcome_payload", "expected_decision", "expected_option_ids"),
    [
        (
            False,
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            "approve",
            ["allow_once", "reject_once"],
        ),
        (
            False,
            {"outcome": {"outcome": "selected", "optionId": "reject_once"}},
            "reject",
            ["allow_once", "reject_once"],
        ),
        (
            False,
            {"outcome": {"outcome": "selected", "optionId": "allow_always"}},
            "reject",
            ["allow_once", "reject_once"],
        ),
        (
            False,
            {"outcome": {"outcome": "cancelled"}},
            "cancel",
            ["allow_once", "reject_once"],
        ),
        (
            True,
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            "approve",
            ["allow_once", "allow_always", "reject_once", "reject_always"],
        ),
        (
            True,
            {"outcome": {"outcome": "selected", "optionId": "allow_always"}},
            "approve",
            ["allow_once", "allow_always", "reject_once", "reject_always"],
        ),
        (
            True,
            {"outcome": {"outcome": "selected", "optionId": "reject_always"}},
            "reject",
            ["allow_once", "allow_always", "reject_once", "reject_always"],
        ),
        (
            True,
            {"outcome": {"outcome": "cancelled"}},
            "cancel",
            ["allow_once", "allow_always", "reject_once", "reject_always"],
        ),
    ],
)
async def test_build_approval_handler_permission_options_and_outcomes(
    allow_persistent: bool,
    outcome_payload: dict[str, Any],
    expected_decision: str,
    expected_option_ids: list[str],
) -> None:
    peer = FakeACPPeer(responses=[outcome_payload])
    handler = build_approval_handler(peer, "sess-9", allow_persistent_approvals=allow_persistent)

    async def write_file(path: str) -> str:
        return path

    tool = Tool(write_file, name="write_file", annotations={"destructiveHint": True})
    decision = await handler(tool, ToolCall(call_id="c2", name="write_file", arguments={"path": "out.txt"}))

    assert decision == expected_decision
    assert len(peer.requests) == 1
    method, params = peer.requests[0]
    assert method == "session/request_permission"
    assert params["sessionId"] == "sess-9"
    assert [opt["optionId"] for opt in params["options"]] == expected_option_ids


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("option_id", "expected_decision"),
    [
        ("allow_always", "approve"),
        ("reject_always", "reject"),
    ],
)
async def test_build_approval_handler_caches_persistent_decisions_per_tool(
    option_id: str,
    expected_decision: str,
) -> None:
    peer = FakeACPPeer(
        responses=[
            {"outcome": {"outcome": "selected", "optionId": option_id}},
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        ]
    )
    handler = build_approval_handler(peer, "sess-9", allow_persistent_approvals=True)

    async def mutate_a(x: str) -> str:
        return x

    async def mutate_b(x: str) -> str:
        return x

    tool_a = Tool(mutate_a, name="mutate_a", annotations={"destructiveHint": True})
    tool_b = Tool(mutate_b, name="mutate_b", annotations={"destructiveHint": True})

    first = await handler(tool_a, ToolCall(call_id="c1", name="mutate_a", arguments={"x": "1"}))
    second = await handler(tool_a, ToolCall(call_id="c2", name="mutate_a", arguments={"x": "2"}))
    other = await handler(tool_b, ToolCall(call_id="c3", name="mutate_b", arguments={"x": "3"}))

    assert first == expected_decision
    assert second == expected_decision
    assert other == "approve"
    assert len(peer.requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("peer",),
    [
        (FakeACPPeer(error=ACPError(INVALID_PARAMS, "boom")),),
        (FakeACPPeer(error=TimeoutError("timed out")),),
        (FakeACPPeer(error=RuntimeError("pending limit reached")),),
        (FakeACPPeer(responses=[{"unexpected": "payload"}]),),
    ],
)
async def test_build_approval_handler_fails_closed_on_rpc_errors_or_invalid_payloads(peer: FakeACPPeer) -> None:
    handler = build_approval_handler(peer, "sess-err")

    async def mutate(x: str) -> str:
        return x

    tool = Tool(mutate, name="mutate", annotations={"destructiveHint": True})
    decision = await handler(tool, ToolCall(call_id="c1", name="mutate", arguments={"x": "1"}))
    assert decision == "reject"


@pytest.mark.anyio
async def test_build_approval_handler_auto_approves_transfer_tool() -> None:
    """Internal AgentGroup transfer_to_agent calls auto-approve without prompting the client."""
    peer = FakeACPPeer()
    handler = build_approval_handler(peer, "sess-transfer")

    async def transfer(target_agent: str, reason: str = "") -> str:
        return f"{target_agent}:{reason}"

    transfer_tool = Tool(transfer, name=TRANSFER_TOOL_NAME)
    decision = await handler(
        transfer_tool,
        ToolCall(call_id="c-tr", name=TRANSFER_TOOL_NAME, arguments={"target_agent": "coder"}),
    )
    assert decision == "approve"
    assert peer.requests == []


@pytest.mark.anyio
async def test_build_available_commands_forwards_request_to_skill_catalog() -> None:
    """build_available_commands forwards the active request to SkillCatalog.list_skills."""
    seen_requests: list[Any] = []

    class _TenantSkillSource:
        async def list_skills(self, request: Any, /) -> tuple[Skill, ...]:
            seen_requests.append(request)
            if getattr(request, "tenant", None) == "acme":
                return (
                    Skill(
                        name="acme-only",
                        description="Scoped skill",
                        uri="skill://acme-only/SKILL.md",
                        frontmatter={"name": "acme-only", "description": "Scoped skill"},
                        files=(SkillFile.from_content("acme-only", "SKILL.md", "# Acme"),),
                    ),
                )
            return ()

        async def get_skill(self, request: Any, name: str, /) -> Skill | None:
            del request, name
            return None

        async def read_file(self, request: Any, skill: Skill, file: SkillFile, /) -> bytes:
            del request, skill, file
            return b""

    class _FakeRequest:
        tenant = "acme"

    req = _FakeRequest()
    catalog = SkillCatalog(sources=[_TenantSkillSource()])
    commands = await build_available_commands(skill_catalog=catalog, request=req)
    assert seen_requests == [req]
    assert commands == [AvailableCommand(name="acme-only", description="Scoped skill")]

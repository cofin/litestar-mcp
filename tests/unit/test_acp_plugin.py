"""Unit tests for the LitestarACP plugin, CLI registration, DI, and package exports."""

from typing import Any

import click
import pytest
from litestar import Litestar, get
from litestar.stores.memory import MemoryStore
from litestar.testing import create_test_client

import litestar_mcp.acp as acp_pkg
from litestar_mcp import LitestarMCP, MCPConfig, MCPSkillsConfig, Skill, SkillFile, mcp_prompt
from litestar_mcp.acp import ACPConfig, ACPService, ACPSessionIndex, LitestarACP
from litestar_mcp.acp.cli import get_acp_plugin
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.serialization import decode_json, encode_json


class _StaticSkillSource:
    """Minimal SkillSource returning a fixed tuple of Skill descriptors."""

    def __init__(self, skills: tuple[Skill, ...]) -> None:
        self._skills = skills

    async def list_skills(self, request: Any, /) -> tuple[Skill, ...]:
        """Return configured skills."""
        del request
        return self._skills

    async def get_skill(self, request: Any, name: str, /) -> Skill | None:
        """Return a matching skill by name."""
        del request
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    async def read_file(self, request: Any, skill: Skill, file: SkillFile, /) -> bytes:
        """Return inline bytes for a skill file."""
        del request, skill
        return file.content or b""


def _send_rpc(ws: Any, payload: dict[str, Any]) -> None:
    """Encode and transmit a JSON-RPC message over a test WebSocket."""
    ws.send_text(encode_json(payload).decode("utf-8"))


def _make_target(kind: str) -> tuple[Agent | AgentGroup | AgentRuntime, MockModelClient | None]:
    """Construct a test Agent, AgentGroup, or pre-built AgentRuntime."""
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Hello "), ModelDelta(event_type="delta", text="ACP")]]
    )
    if kind == "agent":
        return Agent(name="assistant", instructions="Be helpful."), model
    if kind == "group":
        coordinator = Agent(name="lead", instructions="Route requests.")
        specialist = Agent(name="coder", instructions="Write code.")
        return AgentGroup(coordinator=coordinator, specialists=[specialist]), model
    agent = Agent(name="runtime_agent", instructions="Be concise.")
    return AgentRuntime(agent, default_model=model), None


@pytest.mark.parametrize("target_kind", ["agent", "group", "runtime"])
def test_plugin_mounts_websocket_completes_session_and_provides_service(target_kind: str) -> None:
    """LitestarACP mounts /acp, completes initialize/session/prompt, and provides ACPService via DI."""
    target, default_model = _make_target(target_kind)
    plugin = LitestarACP(
        target,
        config=ACPConfig(path="/acp"),
        default_model=default_model,
    )

    assert plugin.config.path == "/acp"
    assert isinstance(plugin.runtime, AgentRuntime)
    assert isinstance(plugin.service, ACPService)

    @get("/acp-service-check")
    async def check_service(acp_service: ACPService) -> dict[str, Any]:
        return {
            "same_instance": acp_service is plugin.service,
            "path": acp_service.config.path,
        }

    with create_test_client(route_handlers=[check_service], plugins=[plugin]) as client:
        resp = client.get("/acp-service-check")
        assert resp.status_code == 200
        assert resp.json() == {"same_instance": True, "path": "/acp"}

        with client.websocket_connect("/acp") as ws:
            _send_rpc(
                ws,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1, "clientCapabilities": {}},
                },
            )
            init_resp = decode_json(ws.receive_text())
            assert init_resp["id"] == 1
            assert init_resp["result"]["protocolVersion"] == 1

            _send_rpc(
                ws,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": "/workspace"},
                },
            )
            new_resp = decode_json(ws.receive_text())
            assert new_resp["id"] == 2
            session_id = new_resp["result"]["sessionId"]
            assert isinstance(session_id, str)

            _send_rpc(
                ws,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "Say hi"}],
                    },
                },
            )
            chunks: list[str] = []
            prompt_resp: dict[str, Any] | None = None
            while prompt_resp is None:
                frame = decode_json(ws.receive_text())
                if frame.get("method") == "session/update":
                    update = frame["params"]["update"]
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        chunks.append(update["content"]["text"])
                elif frame.get("id") == 3:
                    prompt_resp = frame

            assert prompt_resp["result"]["stopReason"] == "end_turn"
            assert "".join(chunks) == "Hello ACP"


def test_plugin_cli_registration_and_app_lookup() -> None:
    """LitestarACP registers the acp CLI group with stdio subcommand and resolves via get_acp_plugin."""
    agent = Agent(name="assistant", instructions="Be concise.")
    plugin = LitestarACP(agent, default_model=MockModelClient())

    root_cli = click.Group(name="litestar")
    plugin.on_cli_init(root_cli)

    assert "acp" in root_cli.commands
    acp_cmd = root_cli.commands["acp"]
    assert isinstance(acp_cmd, click.Group)
    assert "stdio" in acp_cmd.commands

    app = Litestar(plugins=[plugin])
    assert get_acp_plugin(app) is plugin


@pytest.mark.parametrize("mcp_first", [True, False])
def test_plugin_links_mcp_skills_and_prompts_for_slash_commands(mcp_first: bool) -> None:
    """LitestarACP discovers LitestarMCP skills and prompts regardless of plugin registration order."""

    @mcp_prompt(name="review-diff", description="Review a git diff.")
    def review_diff(branch: str = "main") -> str:
        return f"Review diff against {branch}"

    skill_file = SkillFile.from_content("lint-check", "SKILL.md", "Run make lint.")
    skill_source = _StaticSkillSource(
        (
            Skill(
                name="lint-check",
                description="Run repository lint checks.",
                uri="skill://lint-check/SKILL.md",
                frontmatter={"name": "lint-check", "description": "Run repository lint checks."},
                files=(skill_file,),
            ),
        )
    )
    mcp_plugin = LitestarMCP(
        config=MCPConfig(skills=MCPSkillsConfig(sources=(skill_source,))),
        prompts=[review_diff],
    )
    acp_plugin = LitestarACP(
        Agent(name="assistant", instructions="Be concise."),
        default_model=MockModelClient(),
    )
    plugins = [mcp_plugin, acp_plugin] if mcp_first else [acp_plugin, mcp_plugin]

    with (
        create_test_client(route_handlers=[], plugins=plugins) as client,
        client.websocket_connect("/acp") as ws,
    ):
        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
        )
        assert decode_json(ws.receive_text())["id"] == 1

        _send_rpc(
            ws,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": "/workspace"},
            },
        )

        available_commands: list[dict[str, Any]] | None = None
        got_new_result = False
        while not got_new_result or available_commands is None:
            frame = decode_json(ws.receive_text())
            if frame.get("method") == "session/update":
                update = frame["params"]["update"]
                if update.get("sessionUpdate") == "available_commands_update":
                    available_commands = update["availableCommands"]
            elif frame.get("id") == 2:
                got_new_result = True

        names = {cmd["name"] for cmd in available_commands}
        assert {"lint-check", "review-diff"} <= names


def test_plugin_resolves_named_app_store_for_session_index() -> None:
    """LitestarACP resolves config.store_name from app_config.stores when session_index is omitted."""
    memory_store = MemoryStore()
    plugin = LitestarACP(
        Agent(name="assistant", instructions="Be concise."),
        config=ACPConfig(store_name="acp_sessions", session_ttl_seconds=120),
        default_model=MockModelClient(),
    )

    with create_test_client(route_handlers=[], plugins=[plugin], stores={"acp_sessions": memory_store}):
        assert plugin.service.session_index._store is memory_store
        assert plugin.service.session_index._ttl_seconds == 120


def test_plugin_preserves_explicit_session_index_over_store_name() -> None:
    """Explicit session_index passed to LitestarACP is not replaced by config.store_name."""
    explicit_store = MemoryStore()
    explicit_index = ACPSessionIndex(store=explicit_store, ttl_seconds=60)
    plugin = LitestarACP(
        Agent(name="assistant", instructions="Be concise."),
        config=ACPConfig(store_name="acp_sessions"),
        default_model=MockModelClient(),
        session_index=explicit_index,
    )

    with create_test_client(route_handlers=[], plugins=[plugin], stores={"acp_sessions": MemoryStore()}):
        assert plugin.service.session_index is explicit_index


@pytest.mark.parametrize(
    "symbol",
    [
        "ACP_PROTOCOL_VERSION",
        "ACPConfig",
        "ACPConnection",
        "ACPError",
        "ACPMCPServerPolicy",
        "ACPService",
        "ACPSessionIndex",
        "ACPSessionMetadata",
        "ACPStdioContext",
        "LitestarACP",
        "run_acp_stdio",
        "run_acp_stdio_async",
    ],
)
def test_acp_package_public_exports(symbol: str) -> None:
    """Chapter 01 ACP public API symbols are exported from litestar_mcp.acp."""
    assert symbol in acp_pkg.__all__
    assert getattr(acp_pkg, symbol) is not None

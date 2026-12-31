"""Unit tests for the LitestarACP plugin, CLI registration, DI, and package exports."""

import sys
from typing import Any

import anyio
import click
import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency
from litestar.stores.memory import MemoryStore
from litestar.testing import create_test_client

from litestar_mcp import LitestarMCP, MCPConfig, MCPSkillsConfig, Skill, SkillFile, mcp_prompt
from litestar_mcp.acp import ACPConfig, ACPService, ACPSessionIndex, LitestarACP
from litestar_mcp.acp.cli import get_acp_plugin
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.spec import Agent, AgentGroup
from litestar_mcp.core.serialization import decode_json, encode_json
from tests.unit.test_acp_tools import InMemorySkillSource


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
    async def check_service(acp_service: NamedDependency[ACPService]) -> dict[str, Any]:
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
    assert set(acp_cmd.commands) == {"stdio", "bridge"}

    app = Litestar(plugins=[plugin])
    assert get_acp_plugin(app) is plugin


@pytest.mark.parametrize("mcp_first", [True, False])
def test_plugin_links_mcp_skills_and_prompts_for_slash_commands(mcp_first: bool) -> None:
    """LitestarACP discovers LitestarMCP skills and prompts regardless of plugin registration order."""

    @mcp_prompt(name="review-diff", description="Review a git diff.")
    def review_diff(branch: str = "main") -> str:
        return f"Review diff against {branch}"

    skill_file = SkillFile.from_content("lint-check", "SKILL.md", "Run make lint.")
    skill_source = InMemorySkillSource(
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
    """LitestarACP resolves config.store_name from app_config.stores and persists sessions there."""
    memory_store = MemoryStore()
    plugin = LitestarACP(
        Agent(name="assistant", instructions="Be concise."),
        config=ACPConfig(store_name="acp_sessions", session_ttl_seconds=120),
        default_model=MockModelClient(),
    )

    with create_test_client(route_handlers=[], plugins=[plugin], stores={"acp_sessions": memory_store}):

        async def _verify_store_persistence() -> None:
            created = await plugin.service.session_index.create("alice", cwd="/workspace")
            other_reader = ACPSessionIndex(store=memory_store, ttl_seconds=120)
            loaded = await other_reader.get("alice", created.session_id)
            assert loaded == created

        anyio.run(_verify_store_persistence)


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


def test_acp_package_public_exports_keep_optional_dependencies_lazy() -> None:
    """Importing litestar_mcp.acp and litestar_mcp.acp.client keeps websockets and a2a unloaded."""
    prefixes = ("litestar_mcp.acp", "websockets", "a2a")
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if mod.startswith(prefixes)}
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.acp as fresh_acp_pkg
        import litestar_mcp.acp.client as fresh_acp_client

        assert "websockets" not in sys.modules
        assert "a2a" not in sys.modules
        assert fresh_acp_client.ACPClient is fresh_acp_pkg.ACPClient
        expected_symbols = {
            "ACP_PROTOCOL_VERSION",
            "ACPClient",
            "ACPConfig",
            "ACPConnection",
            "ACPError",
            "ACPMCPServerPolicy",
            "ACPProxyConfig",
            "ACPProxyController",
            "ACPService",
            "ACPSessionIndex",
            "ACPSessionMetadata",
            "ACPStdioContext",
            "FilesystemHandler",
            "LitestarACP",
            "SubprocessTerminalHandler",
            "TerminalExitResult",
            "TerminalHandler",
            "TerminalOutputResult",
            "WorkspaceFilesystemHandler",
            "create_acp_proxy_controller",
            "run_acp_bridge",
            "run_acp_stdio",
            "run_acp_stdio_async",
            "run_acp_ws_bridge",
        }
        assert expected_symbols <= set(fresh_acp_pkg.__all__)
        for symbol in fresh_acp_pkg.__all__:
            assert getattr(fresh_acp_pkg, symbol) is not None
        assert "websockets" not in sys.modules
        assert "a2a" not in sys.modules
    finally:
        for mod in list(sys.modules.keys()):
            if mod.startswith(prefixes):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)

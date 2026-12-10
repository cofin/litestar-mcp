"""Integration tests for ACP WebSocket route, stdio runner, and CLI commands."""

import sys
import threading
from collections.abc import AsyncIterator
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from click.testing import CliRunner
from litestar import Litestar
from litestar.cli._utils import LitestarEnv
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException, WebSocketDisconnect
from litestar.handlers import BaseRouteHandler
from litestar.status_codes import WS_1009_MESSAGE_TOO_BIG
from litestar.testing import create_test_client

from litestar_mcp.acp import cli as acp_cli_module
from litestar_mcp.acp.cli import acp_group, get_acp_plugin
from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.plugin import LitestarACP
from litestar_mcp.acp.routes import create_acp_websocket_handler
from litestar_mcp.acp.service import ACPService
from litestar_mcp.acp.stdio import ACPStdioContext, run_acp_stdio, run_acp_stdio_async
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.jsonrpc import INVALID_REQUEST
from litestar_mcp.core.serialization import decode_json, encode_json
from tests.conftest import BridgeBytesSink, BridgeQueuedBytesSource


def _build_service(
    config: ACPConfig | None = None,
    *,
    reply_chunks: tuple[str, ...] = ("Hello ", "from ACP"),
) -> ACPService:
    """Create an ACPService backed by a deterministic MockModelClient."""
    agent = Agent(name="assistant", instructions="Be concise.")
    client = MockModelClient(responses=[[ModelDelta(event_type="delta", text=chunk) for chunk in reply_chunks]])
    runtime = AgentRuntime(agent, default_model=client)
    return ACPService(runtime, config=config)


def _rejecting_guard(connection: ASGIConnection[Any, Any, Any, Any], handler: BaseRouteHandler) -> None:
    """Litestar guard that always denies unauthorized connections."""
    del connection, handler
    raise NotAuthorizedException


def test_acp_websocket_end_to_end() -> None:
    """WebSocket /acp completes initialize, session/new, and streaming session/prompt."""
    config = ACPConfig(
        path="/acp/",
        route_opt={"extra_opt": True, "shared": "from_route_opt"},
        auth="test-token-placeholder",
    )
    service = _build_service(config)
    handler = create_acp_websocket_handler(service, config)

    assert config.path == "/acp"
    assert handler.opt["extra_opt"] is True
    assert handler.opt["shared"] == "from_route_opt"
    assert handler.opt["auth"] == "test-token-placeholder"

    with (
        create_test_client(route_handlers=[handler]) as client,
        client.websocket_connect("/acp") as ws,
    ):
        ws.send_text(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1, "clientCapabilities": {}},
                }
            ).decode("utf-8")
        )
        init_resp = decode_json(ws.receive_text())
        assert init_resp["id"] == 1
        assert init_resp["result"]["protocolVersion"] == 1
        assert init_resp["result"]["agentInfo"]["name"] == "litestar-acp"

        ws.send_text(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": "/workspace"},
                }
            ).decode("utf-8")
        )
        new_resp = decode_json(ws.receive_text())
        assert new_resp["id"] == 2
        session_id = new_resp["result"]["sessionId"]
        assert isinstance(session_id, str)
        assert session_id

        ws.send_text(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "Say hello"}],
                    },
                }
            ).decode("utf-8")
        )

        received_chunks: list[str] = []
        prompt_resp: dict[str, Any] | None = None
        while prompt_resp is None:
            frame = decode_json(ws.receive_text())
            if frame.get("method") == "session/update":
                update = frame["params"]["update"]
                if update.get("sessionUpdate") == "agent_message_chunk":
                    received_chunks.append(update["content"]["text"])
            elif frame.get("id") == 3:
                prompt_resp = frame

        assert "".join(received_chunks) == "Hello from ACP"
        assert prompt_resp["result"]["stopReason"] == "end_turn"


@pytest.mark.parametrize(
    ("config_kwargs", "headers"),
    [
        pytest.param(
            {"allowed_origins": ("https://trusted.example",)},
            {"Origin": "https://evil.example"},
            id="disallowed-origin-allowlist",
        ),
        pytest.param(
            {},
            {"Origin": "https://evil.example"},
            id="cross-origin-fail-closed-default",
        ),
        pytest.param(
            {},
            {"Origin": "null"},
            id="null-origin-rejected",
        ),
        pytest.param(
            {"allowed_hosts": ("api.trusted.example",)},
            {"Host": "evil.example"},
            id="disallowed-host",
        ),
        pytest.param(
            {"allowed_hosts": ("trusted.example",)},
            {"Host": "evil.com@trusted.example"},
            id="host-userinfo-injection-rejected",
        ),
        pytest.param(
            {"allowed_hosts": ("trusted.example",)},
            {"Host": "trusted.example/extra"},
            id="host-path-injection-rejected",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "http://testserver.local:9999"},
            id="cross-port-origin-rejected",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "https://testserver.local"},
            id="cross-scheme-origin-rejected",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "http://evil@testserver.local"},
            id="origin-userinfo-injection-rejected",
        ),
        pytest.param(
            {"guards": (_rejecting_guard,)},
            {},
            id="failing-litestar-guard",
        ),
    ],
)
def test_acp_websocket_handshake_security_rejections(
    config_kwargs: dict[str, Any],
    headers: dict[str, str],
) -> None:
    """Disallowed Origin, disallowed Host, and failing Litestar guards reject before accept."""
    config = ACPConfig(path="/acp", **config_kwargs)
    handler = create_acp_websocket_handler(_build_service(config), config)

    with (
        create_test_client(route_handlers=[handler]) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/acp", headers=headers) as ws,
    ):
        ws.receive_text()


@pytest.mark.parametrize(
    ("config_kwargs", "headers"),
    [
        pytest.param(
            {"allowed_hosts": ("testserver.local",)},
            {"Host": "testserver.local:8080"},
            id="allowed-host-port-stripped",
        ),
        pytest.param(
            {"allowed_hosts": ("testserver.local:8080",)},
            {"Host": "testserver.local:8080"},
            id="allowed-host-exact-host-port",
        ),
        pytest.param(
            {"allowed_hosts": ("localhost:*",)},
            {"Host": "localhost:8765"},
            id="allowed-host-wildcard-port",
        ),
        pytest.param(
            {},
            {"Host": "testserver.local", "Origin": "http://testserver.local"},
            id="same-host-origin-allowed",
        ),
        pytest.param(
            {"allowed_origins": ("https://app.example",)},
            {"Origin": "https://app.example"},
            id="explicit-allowed-origin",
        ),
    ],
)
def test_acp_websocket_allowed_headers_accepted(
    config_kwargs: dict[str, Any],
    headers: dict[str, str],
) -> None:
    """Valid Host and Origin headers pass handshake validation."""
    config = ACPConfig(path="/acp", **config_kwargs)
    handler = create_acp_websocket_handler(_build_service(config), config)

    with (
        create_test_client(route_handlers=[handler]) as client,
        client.websocket_connect("/acp", headers=headers) as ws,
    ):
        ws.send_text(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            ).decode("utf-8")
        )
        resp = decode_json(ws.receive_text())
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"] == 1


def test_acp_websocket_oversized_frame_closes_with_1009() -> None:
    """Inbound WebSocket frames exceeding max_message_bytes close with code 1009."""
    config = ACPConfig(path="/acp", max_message_bytes=128)
    handler = create_acp_websocket_handler(_build_service(config), config)

    with (
        create_test_client(route_handlers=[handler]) as client,
        client.websocket_connect("/acp") as ws,
    ):
        oversized = encode_json(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "padding": "x" * 256},
            }
        ).decode("utf-8")
        ws.send_text(oversized)
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_1009_MESSAGE_TOO_BIG


def test_acp_stdio_async_end_to_end() -> None:
    """run_acp_stdio_async exchanges NDJSON initialize, session/new, and session/prompt cleanly."""
    service = _build_service()

    async def _run() -> list[dict[str, Any]]:
        session_id_holder: list[str] = []

        init_line = (
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            )
            + b"\n"
        )
        new_line = (
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": "/repo"},
                }
            )
            + b"\n"
        )

        receive_stream = BridgeQueuedBytesSource(init_line, new_line)
        send_stream = BridgeBytesSink()
        ctx = ACPStdioContext(owner_id="stdio-user-1")

        await run_acp_stdio_async(
            service,
            receive_stream=receive_stream,
            send_stream=send_stream,
            context=ctx,
        )

        first_frames = [decode_json(bytes(line)) for line in send_stream.buffer.splitlines() if line.strip()]
        assert first_frames[0]["id"] == 1
        assert first_frames[0]["result"]["protocolVersion"] == 1
        assert first_frames[1]["id"] == 2
        session_id = first_frames[1]["result"]["sessionId"]
        session_id_holder.append(session_id)

        prompt_input = (
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            )
            + b"\n"
            + encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id_holder[0],
                        "prompt": [{"type": "text", "text": "Hello stdio"}],
                    },
                }
            )
            + b"\n"
        )
        prompt_receive = BridgeQueuedBytesSource(prompt_input)
        prompt_send = BridgeBytesSink()
        await run_acp_stdio_async(
            service,
            receive_stream=prompt_receive,
            send_stream=prompt_send,
            context=ctx,
        )
        load_input = (
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            )
            + b"\n"
            + encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/load",
                    "params": {"sessionId": session_id_holder[0]},
                }
            )
            + b"\n"
        )
        load_receive = BridgeQueuedBytesSource(load_input)
        load_send = BridgeBytesSink()
        await run_acp_stdio_async(
            service,
            receive_stream=load_receive,
            send_stream=load_send,
            context=ctx,
        )
        load_frames = [decode_json(bytes(line)) for line in load_send.buffer.splitlines() if line.strip()]
        replayed = [
            f["params"]["update"]
            for f in load_frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") in {"user_message_chunk", "agent_message_chunk"}
        ]
        assert replayed == [
            {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "Hello stdio"}},
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hello from ACP"}},
        ]
        return [decode_json(bytes(line)) for line in prompt_send.buffer.splitlines() if line.strip()]

    frames = anyio.run(_run)
    updates = [
        f["params"]["update"]["content"]["text"]
        for f in frames
        if f.get("method") == "session/update" and f["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    responses = {f["id"]: f for f in frames if "id" in f}

    assert "".join(updates) == "Hello from ACP"
    assert responses[1]["result"]["protocolVersion"] == 1
    assert responses[3]["result"]["stopReason"] == "end_turn"


def test_acp_stdio_oversized_line_returns_invalid_request() -> None:
    """Stdio transport rejects oversized lines with -32600 without losing subsequent lines."""
    config = ACPConfig(max_message_bytes=96)
    service = _build_service(config)

    async def _run() -> list[dict[str, Any]]:
        oversized_line = (
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"x":"' + b"a" * 200 + b'"}}'
        ) + b"\n"
        valid_line = (
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            )
            + b"\n"
        )
        recv = BridgeQueuedBytesSource(oversized_line, valid_line)
        send = BridgeBytesSink()
        await run_acp_stdio_async(service, config=config, receive_stream=recv, send_stream=send)
        return [decode_json(bytes(line)) for line in send.buffer.splitlines() if line.strip()]

    frames = anyio.run(_run)
    assert len(frames) == 2
    assert frames[0]["error"]["code"] == INVALID_REQUEST
    assert frames[1]["id"] == 2
    assert frames[1]["result"]["protocolVersion"] == 1


def test_run_acp_stdio_keeps_stdout_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_acp_stdio redirects Python print output to stderr while emitting NDJSON to stdout.buffer."""

    class _NoisyModelClient:
        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Any,
            tools: Any,
        ) -> AsyncIterator[ModelDelta]:
            del system_instruction, messages, tools
            sys.stdout.write("diagnostic noise that must not hit stdout\n")
            yield ModelDelta(event_type="delta", text="clean")

    agent = Agent(name="noisy", instructions="Print while running.")
    service = ACPService(AgentRuntime(agent, default_model=_NoisyModelClient()))

    async def _seed_session() -> str:
        meta = await service.session_index.create("anonymous", cwd="/work", session_id="sess-noisy")
        return meta.session_id

    seeded_session_id = anyio.run(_seed_session)
    stdin_payload = (
        encode_json(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1},
            }
        )
        + b"\n"
        + encode_json(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": seeded_session_id,
                    "prompt": [{"type": "text", "text": "speak"}],
                },
            }
        )
        + b"\n"
    )
    fake_stdin = SimpleNamespace(buffer=BytesIO(stdin_payload))
    raw_stdout = BytesIO()
    fake_stdout = SimpleNamespace(buffer=raw_stdout, write=len, flush=lambda: None)
    fake_stderr = StringIO()

    monkeypatch.setattr("litestar_mcp.acp.stdio.sys.stdin", fake_stdin)
    monkeypatch.setattr("litestar_mcp.acp.stdio.sys.stdout", fake_stdout)
    monkeypatch.setattr("litestar_mcp.acp.stdio.sys.stderr", fake_stderr)

    run_acp_stdio(service)

    raw_bytes = raw_stdout.getvalue()
    assert b"diagnostic noise" not in raw_bytes
    assert "diagnostic noise that must not hit stdout" in fake_stderr.getvalue()
    frames = [decode_json(line) for line in raw_bytes.splitlines() if line.strip()]
    responses = {f["id"]: f for f in frames if "id" in f}
    assert responses[1]["result"]["protocolVersion"] == 1
    assert responses[2]["result"]["stopReason"] == "end_turn"


def test_acp_websocket_disconnect_cancels_in_flight_prompt() -> None:
    """Abrupt WebSocket disconnect immediately cancels an in-flight session/prompt turn."""
    started = threading.Event()
    cancelled = threading.Event()

    class _HangingModel:
        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Any,
            tools: Any,
        ) -> AsyncIterator[ModelDelta]:
            del system_instruction, messages, tools
            started.set()
            try:
                await anyio.sleep(30.0)
                yield ModelDelta(event_type="delta", text="late")
            finally:
                cancelled.set()

    config = ACPConfig(path="/acp")
    service = ACPService(AgentRuntime(Agent(name="slow", model=_HangingModel())), config=config)
    handler = create_acp_websocket_handler(service, config)

    with (
        create_test_client(route_handlers=[handler]) as client,
        client.websocket_connect("/acp") as ws,
    ):
        ws.send_text(
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}).decode(
                "utf-8"
            )
        )
        assert decode_json(ws.receive_text())["id"] == 1
        ws.send_text(
            encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/work"}}).decode(
                "utf-8"
            )
        )
        sid = decode_json(ws.receive_text())["result"]["sessionId"]
        ws.send_text(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hang"}]},
                }
            ).decode("utf-8")
        )
        assert started.wait(timeout=2.0)
        ws.close()

    assert cancelled.wait(timeout=2.0)


def test_acp_cli_group_and_stdio_command_registration() -> None:
    """acp_group registers the stdio subcommand and renders Click help."""
    assert "stdio" in acp_group.commands
    runner = CliRunner()
    result = runner.invoke(acp_group, ["--help"], obj=Mock(app=None))
    assert result.exit_code == 0
    assert "stdio" in result.output


def test_acp_cli_get_acp_plugin_missing_raises() -> None:
    """get_acp_plugin raises RuntimeError when LitestarACP is not registered."""
    app = Litestar(route_handlers=[])
    with pytest.raises(RuntimeError, match="LitestarACP"):
        get_acp_plugin(app)


def test_acp_cli_stdio_runs_inside_app_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Litestar acp stdio enters app.lifespan() before running run_acp_stdio_async."""
    events: list[str] = []

    def _on_startup() -> None:
        events.append("startup")

    def _on_shutdown() -> None:
        events.append("shutdown")

    plugin = LitestarACP(
        Agent(name="assistant", model=MockModelClient(responses=[[ModelDelta("delta", text="hi")]])),
    )
    app = Litestar(route_handlers=[], plugins=[plugin], on_startup=[_on_startup], on_shutdown=[_on_shutdown])

    async def _fake_run_acp_stdio_async(
        svc: ACPService,
        *,
        config: ACPConfig | None = None,
        receive_stream: Any = None,
        send_stream: Any = None,
        context: Any = None,
    ) -> None:
        del config, receive_stream, send_stream, context
        assert svc is plugin.service
        events.append("stdio")

    monkeypatch.setattr(acp_cli_module, "run_acp_stdio_async", _fake_run_acp_stdio_async)
    monkeypatch.setattr(acp_cli_module, "create_stdin_stream", BridgeQueuedBytesSource)
    monkeypatch.setattr(acp_cli_module, "create_stdout_stream", BridgeBytesSink)

    runner = CliRunner()
    env = LitestarEnv(app_path="tests.integration.test_acp_transports:app", app=app, cwd=Path.cwd())
    result = runner.invoke(acp_cli_module.acp_group, ["stdio"], obj=env)

    assert result.exit_code == 0, result.output
    assert events == ["startup", "stdio", "shutdown"]

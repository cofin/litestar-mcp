"""Unit tests for Python ACPClient (from_connection, from_subprocess, from_websocket)."""

import builtins
import contextlib
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest

from litestar_mcp.acp.client import ACPClient
from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.handlers import SubprocessTerminalHandler, WorkspaceFilesystemHandler
from litestar_mcp.acp.models import ACP_RESOURCE_NOT_FOUND, ACPError
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND
from litestar_mcp.core.serialization import decode_json, encode_json
from tests.unit.test_acp_connection import make_duplex_connections


class FakeWebSocket:
    """Minimal fake WebSocket matching `websockets` client `.recv()`/`.send()`/`.close()`."""

    def __init__(self, responder: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        self._responder = responder
        self._send_stream, self._recv_stream = anyio.create_memory_object_stream[str | None](32)
        self.closed = False
        self.sent_frames: list[str] = []

    async def send(self, message: str) -> None:
        self.sent_frames.append(message)
        payload = decode_json(message)
        reply = self._responder(payload)
        if reply is not None:
            await self._send_stream.send(encode_json(reply).decode("utf-8"))

    async def recv(self) -> str:
        item = await self._recv_stream.receive()
        if item is None:
            raise anyio.EndOfStream
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            with contextlib.suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                await self._send_stream.send(None)
            await self._send_stream.aclose()
            await self._recv_stream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enable_fs", "allow_write", "enable_terminal", "expected_caps"),
    [
        (False, False, False, {}),
        (True, True, False, {"fs": {"readTextFile": True, "writeTextFile": True}}),
        (True, False, False, {"fs": {"readTextFile": True, "writeTextFile": False}}),
        (False, False, True, {"terminal": True}),
        (True, True, True, {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}),
    ],
)
async def test_acp_client_initialize_advertises_matching_capabilities(
    tmp_path: Path,
    enable_fs: bool,
    allow_write: bool,
    enable_terminal: bool,
    expected_caps: dict[str, Any],
) -> None:
    captured_params: list[dict[str, Any]] = []

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del conn
        assert method == "initialize"
        captured_params.append(params)
        return {"protocolVersion": 1, "agentCapabilities": {}}

    client_conn, server_conn = make_duplex_connections(server_on_request=on_request)
    fs_handler = WorkspaceFilesystemHandler(tmp_path, allow_write=allow_write) if enable_fs else None
    terminal_handler = SubprocessTerminalHandler(tmp_path) if enable_terminal else None

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(
            client_conn,
            fs_handler=fs_handler,
            terminal_handler=terminal_handler,
            client_info={"name": "test-client", "version": "1.0.0"},
        ) as client:
            result = await client.initialize()
            assert result["protocolVersion"] == 1
        await server_conn.close()
        tg.cancel_scope.cancel()

    assert len(captured_params) == 1
    assert captured_params[0]["protocolVersion"] == 1
    assert captured_params[0]["clientCapabilities"] == expected_caps
    assert captured_params[0]["clientInfo"] == {"name": "test-client", "version": "1.0.0"}


@pytest.mark.anyio
async def test_acp_client_session_lifecycle_rpcs() -> None:
    received_requests: list[tuple[str, dict[str, Any]]] = []
    static_replies: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "initialize": lambda _p: {"protocolVersion": 1},
        "session/new": lambda _p: {"sessionId": "sess-1"},
        "session/load": lambda p: {"sessionId": p["sessionId"]},
        "session/resume": lambda p: {"sessionId": p["sessionId"]},
        "session/list": lambda _p: {"sessions": [{"sessionId": "sess-1", "cwd": "/work"}], "nextCursor": None},
        "session/fork": lambda _p: {"sessionId": "sess-2"},
        "session/close": lambda _p: {},
        "session/set_mode": lambda _p: {},
        "session/set_config_option": lambda p: {
            "configOptions": [{"id": p["configId"], "currentValue": p["value"]}],
        },
    }

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del conn
        received_requests.append((method, params))
        builder = static_replies.get(method)
        if builder is None:
            raise ACPError(METHOD_NOT_FOUND, f"Unexpected method: {method}")
        return builder(params)

    client_conn, server_conn = make_duplex_connections(server_on_request=on_request)

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn) as client:
            await client.initialize()
            new_res = await client.new_session(
                "/work",
                mcp_servers=[{"name": "docs", "type": "http", "url": "https://example.com"}],
            )
            assert new_res == {"sessionId": "sess-1"}
            assert await client.load_session("sess-1", "/work") == {"sessionId": "sess-1"}
            assert await client.resume_session("sess-1", "/work") == {"sessionId": "sess-1"}
            list_res = await client.list_sessions(cwd="/work", cursor="c1")
            assert list_res["sessions"][0]["sessionId"] == "sess-1"
            assert await client.fork_session("sess-1", "/work") == {"sessionId": "sess-2"}
            assert await client.set_mode("sess-1", "reviewer") == {}
            cfg_res = await client.set_config_option("sess-1", "verbosity", "high")
            assert cfg_res["configOptions"][0]["currentValue"] == "high"
            assert await client.close_session("sess-1") == {}
        await server_conn.close()
        tg.cancel_scope.cancel()

    assert [method for method, _ in received_requests] == [
        "initialize",
        "session/new",
        "session/load",
        "session/resume",
        "session/list",
        "session/fork",
        "session/set_mode",
        "session/set_config_option",
        "session/close",
    ]


@pytest.mark.anyio
async def test_acp_client_prompt_streaming_and_cancel() -> None:
    prompt_calls: list[dict[str, Any]] = []
    received_notifications: list[tuple[str, dict[str, Any]]] = []
    cancel_arrived = anyio.Event()

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        assert method == "session/prompt"
        prompt_calls.append(params)
        await conn.send_notification(
            "session/update",
            {
                "sessionId": "other-session",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ignored"}},
            },
        )
        await conn.send_notification(
            "session/update",
            {
                "sessionId": params["sessionId"],
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello "}},
            },
        )
        await conn.send_notification(
            "session/update",
            {
                "sessionId": params["sessionId"],
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "world"}},
            },
        )
        return {"stopReason": "end_turn"}

    async def on_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
        del conn
        received_notifications.append((method, params))
        if method == "session/cancel":
            cancel_arrived.set()

    client_conn, server_conn = make_duplex_connections(
        server_on_request=on_request,
        server_on_notification=on_notification,
    )

    async_updates: list[dict[str, Any]] = []
    sync_updates: list[dict[str, Any]] = []

    async def collect_async(update: dict[str, Any]) -> None:
        async_updates.append(update)

    def collect_sync(update: dict[str, Any]) -> None:
        sync_updates.append(update)

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn) as client:
            prompt_res = await client.prompt("sess-1", "hi there", on_update=collect_async)
            assert prompt_res == {"stopReason": "end_turn"}
            assert [u["content"]["text"] for u in async_updates] == ["hello ", "world"]

            block_res = await client.prompt(
                "sess-1",
                [{"type": "text", "text": "structured"}],
                on_update=collect_sync,
            )
            assert block_res == {"stopReason": "end_turn"}
            assert [u["content"]["text"] for u in sync_updates] == ["hello ", "world"]

            await client.cancel("sess-1")
            with anyio.fail_after(2.0):
                await cancel_arrived.wait()
            await server_conn.send_notification(
                "session/update",
                {
                    "sessionId": "sess-1",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "after"}},
                },
            )
            await anyio.lowlevel.checkpoint()
            assert [u["content"]["text"] for u in async_updates] == ["hello ", "world"]
            assert [u["content"]["text"] for u in sync_updates] == ["hello ", "world"]
        await server_conn.close()
        tg.cancel_scope.cancel()

    assert prompt_calls[0]["prompt"] == [{"type": "text", "text": "hi there"}]
    assert prompt_calls[1]["prompt"] == [{"type": "text", "text": "structured"}]
    assert received_notifications == [("session/cancel", {"sessionId": "sess-1"})]


@pytest.mark.anyio
async def test_acp_client_prompt_cleans_up_listener_on_error() -> None:
    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del method, params, conn
        raise ACPError(INVALID_PARAMS, "bad prompt")

    client_conn, server_conn = make_duplex_connections(server_on_request=on_request)

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        seen_after_error: list[dict[str, Any]] = []
        async with ACPClient.from_connection(client_conn) as client:
            with pytest.raises(ACPError) as exc_info:
                await client.prompt("sess-err", "boom", on_update=seen_after_error.append)
            assert exc_info.value.code == INVALID_PARAMS
            await server_conn.send_notification(
                "session/update",
                {
                    "sessionId": "sess-err",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "late"}},
                },
            )
            await anyio.lowlevel.checkpoint()
            assert seen_after_error == []
        await server_conn.close()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_acp_client_prompt_outlives_connection_request_timeout() -> None:
    """A turn longer than the connection request timeout still returns its result."""

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del method, params, conn
        await anyio.sleep(0.2)
        return {"stopReason": "end_turn"}

    client_conn, server_conn = make_duplex_connections(server_on_request=on_request, client_request_timeout=0.05)

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn) as client:
            assert await client.prompt("sess-1", "slow turn") == {"stopReason": "end_turn"}
        await server_conn.close()
        tg.cancel_scope.cancel()


def _make_stalled_prompt_server() -> tuple[ACPConnection, ACPConnection, anyio.Event, anyio.Event, list[str]]:
    """Wire connections to a server whose prompt never finishes and that records `session/cancel`."""
    prompt_started = anyio.Event()
    cancel_arrived = anyio.Event()
    cancelled_sessions: list[str] = []

    async def on_request(method: str, params: dict[str, Any], conn: ACPConnection) -> dict[str, Any]:
        del method, params, conn
        prompt_started.set()
        await anyio.sleep(30.0)
        return {"stopReason": "end_turn"}

    async def on_notification(method: str, params: dict[str, Any], conn: ACPConnection) -> None:
        del conn
        if method == "session/cancel":
            cancelled_sessions.append(params["sessionId"])
            cancel_arrived.set()

    client_conn, server_conn = make_duplex_connections(
        server_on_request=on_request,
        server_on_notification=on_notification,
    )
    return client_conn, server_conn, prompt_started, cancel_arrived, cancelled_sessions


@pytest.mark.anyio
async def test_acp_client_prompt_timeout_raises_and_sends_session_cancel() -> None:
    client_conn, server_conn, _, cancel_arrived, cancelled_sessions = _make_stalled_prompt_server()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn) as client:
            with pytest.raises(TimeoutError):
                await client.prompt("sess-1", "never finishes", timeout=0.05)
            with anyio.fail_after(2.0):
                await cancel_arrived.wait()
        await server_conn.close()
        tg.cancel_scope.cancel()

    assert cancelled_sessions == ["sess-1"]


@pytest.mark.anyio
async def test_acp_client_prompt_sends_session_cancel_when_caller_is_cancelled() -> None:
    client_conn, server_conn, prompt_started, cancel_arrived, cancelled_sessions = _make_stalled_prompt_server()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn) as client:
            async with anyio.create_task_group() as caller:
                caller.start_soon(client.prompt, "sess-1", "never finishes")
                await prompt_started.wait()
                caller.cancel_scope.cancel()
            with anyio.fail_after(2.0):
                await cancel_arrived.wait()
        await server_conn.close()
        tg.cancel_scope.cancel()

    assert cancelled_sessions == ["sess-1"]


@pytest.mark.anyio
async def test_acp_client_terminal_create_missing_command_returns_invalid_params(tmp_path: Path) -> None:
    client_conn, server_conn = make_duplex_connections()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn, terminal_handler=SubprocessTerminalHandler(tmp_path)):
            with pytest.raises(ACPError) as exc_info:
                await server_conn.send_request(
                    "terminal/create",
                    {"sessionId": "s1", "command": "acp-command-that-does-not-exist"},
                )
            assert exc_info.value.code == INVALID_PARAMS
        await server_conn.close()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "params", "expected_code"),
    [
        ("fs/read_text_file", {"sessionId": "s1", "path": "a.txt"}, METHOD_NOT_FOUND),
        ("fs/write_text_file", {"sessionId": "s1", "path": "a.txt", "content": "x"}, METHOD_NOT_FOUND),
        ("terminal/create", {"sessionId": "s1", "command": sys.executable}, METHOD_NOT_FOUND),
        ("terminal/output", {"sessionId": "s1", "terminalId": "t1"}, METHOD_NOT_FOUND),
        ("terminal/wait_for_exit", {"sessionId": "s1", "terminalId": "t1"}, METHOD_NOT_FOUND),
        ("terminal/kill", {"sessionId": "s1", "terminalId": "t1"}, METHOD_NOT_FOUND),
        ("terminal/release", {"sessionId": "s1", "terminalId": "t1"}, METHOD_NOT_FOUND),
    ],
)
async def test_acp_client_fail_closed_disabled_handlers(
    method: str,
    params: dict[str, Any],
    expected_code: int,
) -> None:
    client_conn, server_conn = make_duplex_connections()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn):
            with pytest.raises(ACPError) as exc_info:
                await server_conn.send_request(method, params)
            assert exc_info.value.code == expected_code
        await server_conn.close()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_acp_client_fail_closed_permission_handler_returns_cancelled() -> None:
    client_conn, server_conn = make_duplex_connections()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient.from_connection(client_conn):
            result = await server_conn.send_request(
                "session/request_permission",
                {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "tc1", "title": "write"},
                    "options": [{"optionId": "allow_once", "name": "Allow", "kind": "allow_once"}],
                },
            )
            assert result == {"outcome": {"outcome": "cancelled"}}
        await server_conn.close()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "env_payload",
    [
        [{"name": "ACP_TEST_VAR", "value": "from-list"}],
        {"ACP_TEST_VAR": "from-dict"},
    ],
)
async def test_acp_client_dispatches_fs_terminal_and_permission_handlers(
    tmp_path: Path,
    env_payload: list[dict[str, str]] | dict[str, str],
) -> None:
    fs_handler = WorkspaceFilesystemHandler(tmp_path)
    terminal_handler = SubprocessTerminalHandler(tmp_path)

    async def on_permission(params: dict[str, Any]) -> dict[str, Any]:
        assert params["sessionId"] == "s1"
        return {"outcome": {"outcome": "selected", "optionId": "allow_once"}}

    client_conn, server_conn = make_duplex_connections()

    async with anyio.create_task_group() as tg:
        tg.start_soon(server_conn.run)
        async with ACPClient(
            client_conn,
            fs_handler=fs_handler,
            terminal_handler=terminal_handler,
            permission_handler=on_permission,
        ):
            tg.start_soon(client_conn.run)

            write_res = await server_conn.send_request(
                "fs/write_text_file",
                {"sessionId": "s1", "path": "notes.txt", "content": "alpha\nbeta\ngamma\n"},
            )
            assert write_res == {}

            read_res = await server_conn.send_request(
                "fs/read_text_file",
                {"sessionId": "s1", "path": "notes.txt", "line": 2, "limit": 1},
            )
            assert read_res == {"content": "beta\n"}

            with pytest.raises(ACPError) as escape_exc:
                await server_conn.send_request(
                    "fs/read_text_file",
                    {"sessionId": "s1", "path": "../outside.txt"},
                )
            assert escape_exc.value.code == INVALID_PARAMS

            with pytest.raises(ACPError) as missing_exc:
                await server_conn.send_request(
                    "fs/read_text_file",
                    {"sessionId": "s1", "path": "does-not-exist.txt"},
                )
            assert missing_exc.value.code == ACP_RESOURCE_NOT_FOUND

            create_res = await server_conn.send_request(
                "terminal/create",
                {
                    "sessionId": "s1",
                    "command": sys.executable,
                    "args": ["-c", "import os; print(os.environ['ACP_TEST_VAR'])"],
                    "env": env_payload,
                },
            )
            terminal_id = create_res["terminalId"]
            assert isinstance(terminal_id, str)

            exit_res = await server_conn.send_request(
                "terminal/wait_for_exit",
                {"sessionId": "s1", "terminalId": terminal_id},
            )
            assert exit_res == {"exitCode": 0, "signal": None}

            out_res = await server_conn.send_request(
                "terminal/output",
                {"sessionId": "s1", "terminalId": terminal_id},
            )
            expected_val = env_payload[0]["value"] if isinstance(env_payload, list) else env_payload["ACP_TEST_VAR"]
            assert out_res["output"].strip() == expected_val
            assert out_res["truncated"] is False
            assert out_res["exitStatus"] == {"exitCode": 0, "signal": None}

            kill_res = await server_conn.send_request(
                "terminal/kill",
                {"sessionId": "s1", "terminalId": terminal_id},
            )
            assert kill_res == {}

            release_res = await server_conn.send_request(
                "terminal/release",
                {"sessionId": "s1", "terminalId": terminal_id},
            )
            assert release_res == {}

            with pytest.raises(ACPError) as unknown_term_exc:
                await server_conn.send_request(
                    "terminal/output",
                    {"sessionId": "s1", "terminalId": terminal_id},
                )
            assert unknown_term_exc.value.code == ACP_RESOURCE_NOT_FOUND

            with pytest.raises(ACPError) as cwd_escape_exc:
                await server_conn.send_request(
                    "terminal/create",
                    {"sessionId": "s1", "command": sys.executable, "cwd": ".."},
                )
            assert cwd_escape_exc.value.code == INVALID_PARAMS

            perm_res = await server_conn.send_request(
                "session/request_permission",
                {"sessionId": "s1", "toolCall": {"toolCallId": "tc1"}, "options": []},
            )
            assert perm_res == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
        await server_conn.close()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_acp_client_from_subprocess_round_trip_and_cleanup(tmp_path: Path) -> None:
    echo_script = (
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if 'id' in msg:\n"
        "        method = msg.get('method')\n"
        "        result = {'protocolVersion': 1, 'echoMethod': method, 'params': msg.get('params')}\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}) + '\\n')\n"
        "        sys.stdout.flush()\n"
    )
    async with ACPClient.from_subprocess([sys.executable, "-u", "-c", echo_script]) as client:
        init_res = await client.initialize()
        assert init_res["protocolVersion"] == 1
        assert init_res["echoMethod"] == "initialize"

        sess_res = await client.new_session(str(tmp_path))
        assert sess_res["echoMethod"] == "session/new"


@pytest.mark.anyio
async def test_acp_client_from_subprocess_terminates_on_caller_exception() -> None:
    sleep_script = "import time; time.sleep(30)"
    with pytest.raises(RuntimeError, match="caller failed"):
        async with ACPClient.from_subprocess([sys.executable, "-c", sleep_script]):
            msg = "caller failed"
            raise RuntimeError(msg)


@pytest.mark.anyio
async def test_acp_client_from_subprocess_empty_command_raises() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        async with ACPClient.from_subprocess([]):
            pass


@pytest.mark.anyio
async def test_acp_client_from_websocket_missing_websockets_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def blocked_import(
        name: str,
        globals_: dict[str, Any] | None = None,
        locals_: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "websockets" or name.startswith("websockets."):
            raise ImportError
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked_import)

    with pytest.raises(MissingDependencyError) as exc_info:
        async with ACPClient.from_websocket("ws://localhost:8000/acp"):
            pass

    assert exc_info.value.package == "websockets"
    assert exc_info.value.extra == "acp"
    assert "litestar-mcp[acp]" in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("use_async_token", [False, True])
async def test_acp_client_from_websocket_with_injected_connect_fn_and_token_provider(
    use_async_token: bool,
) -> None:
    captured_connect: dict[str, Any] = {}

    def responder(payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("method") == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"protocolVersion": 1, "agentInfo": {"name": "fake-ws", "version": "0.1"}},
            }
        return None

    fake_ws = FakeWebSocket(responder)

    @contextlib.asynccontextmanager
    async def fake_connect(
        url: str,
        *,
        additional_headers: dict[str, str] | None = None,
        max_size: int | None = None,
    ) -> AsyncIterator[FakeWebSocket]:
        captured_connect["url"] = url
        captured_connect["additional_headers"] = additional_headers
        captured_connect["max_size"] = max_size
        try:
            yield fake_ws
        finally:
            await fake_ws.close()

    async def async_token() -> str:
        return "test-token-placeholder"

    def sync_token() -> str:
        return "test-token-placeholder"

    token_provider = async_token if use_async_token else sync_token

    async with ACPClient.from_websocket(
        "wss://agent.example.test/acp",
        headers={"X-Tenant": "acme"},
        token_provider=token_provider,
        connect_fn=fake_connect,
    ) as client:
        result = await client.initialize()
        assert result["protocolVersion"] == 1
        assert result["agentInfo"]["name"] == "fake-ws"

    assert captured_connect["url"] == "wss://agent.example.test/acp"
    assert captured_connect["additional_headers"] == {
        "X-Tenant": "acme",
        "Authorization": "Bearer test-token-placeholder",
    }
    assert fake_ws.closed is True


@pytest.mark.anyio
async def test_acp_client_from_websocket_rejects_newline_in_token() -> None:
    def fake_connect(*_args: Any, **_kwargs: Any) -> Any:
        msg = "should not connect"
        raise AssertionError(msg)

    with pytest.raises(ValueError, match="newline"):
        async with ACPClient.from_websocket(
            "ws://localhost:8000/acp",
            token_provider=lambda: "bad\ntoken",
            connect_fn=fake_connect,
        ):
            pass

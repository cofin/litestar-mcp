"""Unit tests for the ACP stdio-to-WebSocket bridge and CLI commands."""

import asyncio
import contextlib
import io
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from anyio.abc import ByteReceiveStream, ByteSendStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from click.testing import CliRunner
from litestar import Litestar
from litestar.cli._utils import LitestarEnv

from litestar_mcp.acp import ACPConfig, LitestarACP
from litestar_mcp.acp.bridge import (
    DEFAULT_ACP_MAX_MESSAGE_BYTES,
    run_acp_bridge,
    run_acp_ws_bridge,
)
from litestar_mcp.acp.cli import acp_group
from litestar_mcp.agent.models import MockModelClient
from litestar_mcp.agent.spec import Agent
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import decode_json, encode_json
from tests.conftest import BridgeBytesSink, BridgeQueuedBytesSource


class _MemoryByteReceiveStream(ByteReceiveStream):
    """In-memory AnyIO `ByteReceiveStream` backed by a memory object receive stream."""

    def __init__(self, stream: MemoryObjectReceiveStream[bytes]) -> None:
        self._stream = stream

    async def receive(self, max_bytes: int = 65536) -> bytes:
        del max_bytes
        return await self._stream.receive()

    async def aclose(self) -> None:
        await self._stream.aclose()


class _MemoryByteSendStream(ByteSendStream):
    """In-memory AnyIO `ByteSendStream` backed by a memory object send stream."""

    def __init__(self, stream: MemoryObjectSendStream[bytes]) -> None:
        self._stream = stream

    async def send(self, item: bytes) -> None:
        await self._stream.send(item)

    async def aclose(self) -> None:
        await self._stream.aclose()


class _FakeWebSocket:
    """In-memory WebSocket double supporting bidirectional async send and iteration."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False
        self._in_send, self._in_recv = anyio.create_memory_object_stream[str | bytes](32)
        self._out_send, self._out_recv = anyio.create_memory_object_stream[str](32)

    async def send(self, payload: str) -> None:
        self.sent.append(payload)
        await self._out_send.send(payload)

    async def receive_from_client(self) -> str:
        return await self._out_recv.receive()

    async def push_from_server(self, payload: str | bytes) -> None:
        await self._in_send.send(payload)

    async def close_server(self) -> None:
        await self._in_send.aclose()

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[str | bytes]:
        async for frame in self._in_recv:
            yield frame

    async def close(self) -> None:
        self.closed = True
        await self._in_send.aclose()
        await self._out_send.aclose()


def _make_fake_connector(
    ws: _FakeWebSocket,
    captured: dict[str, Any],
) -> Callable[..., Any]:
    """Create a fake `connect_fn` capturing call arguments and yielding `ws`."""

    @contextlib.asynccontextmanager
    async def _connect(
        url: str,
        *,
        additional_headers: dict[str, str] | None = None,
        max_size: int | None = None,
    ) -> AsyncIterator[_FakeWebSocket]:
        captured["url"] = url
        captured["headers"] = dict(additional_headers or {})
        captured["max_size"] = max_size
        try:
            yield ws
        finally:
            await ws.close()

    return _connect


async def _read_json_line(stream: MemoryObjectReceiveStream[bytes]) -> dict[str, Any]:
    """Read one newline-delimited JSON object from an AnyIO memory receive stream."""
    raw = await stream.receive()
    assert raw.endswith(b"\n")
    return cast("dict[str, Any]", decode_json(raw.strip()))


def test_bidirectional_relay_and_clean_eof() -> None:
    """Bridge relays client-to-server and server-to-client JSON-RPC frames and exits 0 on EOF."""

    async def _scenario() -> None:
        stdin_send, stdin_recv = anyio.create_memory_object_stream[bytes](16)
        stdout_send, stdout_recv = anyio.create_memory_object_stream[bytes](16)
        stderr = io.StringIO()
        ws = _FakeWebSocket()
        captured: dict[str, Any] = {}
        exit_codes: list[int] = []

        async def _run_bridge_task() -> None:
            code = await run_acp_ws_bridge(
                "ws://agent.local/acp",
                stdin=_MemoryByteReceiveStream(stdin_recv),
                stdout=_MemoryByteSendStream(stdout_send),
                stderr=stderr,
                connect_fn=_make_fake_connector(ws, captured),
            )
            exit_codes.append(code)

        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_bridge_task)

            prompt_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/prompt",
                "params": {"sessionId": "s-1", "prompt": [{"type": "text", "text": "Run tests"}]},
            }
            await stdin_send.send(b"\n" + encode_json(prompt_req) + b"\n")
            received_prompt = decode_json(await ws.receive_from_client())
            assert received_prompt == prompt_req

            perm_req = {
                "jsonrpc": "2.0",
                "id": "srv-1",
                "method": "session/request_permission",
                "params": {"sessionId": "s-1", "toolCall": {"toolCallId": "tc-1", "title": "Read file"}},
            }
            await ws.push_from_server(encode_json(perm_req).decode("utf-8"))
            stdout_perm = await _read_json_line(stdout_recv)
            assert stdout_perm == perm_req

            perm_resp = {"jsonrpc": "2.0", "id": "srv-1", "result": {"outcome": {"outcome": "selected"}}}
            await stdin_send.send(encode_json(perm_resp) + b"\n")
            received_perm_resp = decode_json(await ws.receive_from_client())
            assert received_perm_resp == perm_resp

            prompt_resp = {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}
            await ws.push_from_server(encode_json(prompt_resp))
            stdout_prompt_resp = await _read_json_line(stdout_recv)
            assert stdout_prompt_resp == prompt_resp

            await stdin_send.aclose()

        assert exit_codes == [0]
        assert ws.closed is True
        assert stderr.getvalue() == ""

    anyio.run(_scenario)


def test_clean_websocket_close_returns_zero() -> None:
    """Bridge cancels stdin pump and returns 0 when the remote WebSocket closes cleanly."""

    async def _scenario() -> None:
        stdin_send, stdin_recv = anyio.create_memory_object_stream[bytes](4)
        stdout_send, stdout_recv = anyio.create_memory_object_stream[bytes](4)
        stderr = io.StringIO()
        ws = _FakeWebSocket()
        captured: dict[str, Any] = {}
        await ws.close_server()

        code = await run_acp_ws_bridge(
            "ws://agent.local/acp",
            stdin=_MemoryByteReceiveStream(stdin_recv),
            stdout=_MemoryByteSendStream(stdout_send),
            stderr=stderr,
            connect_fn=_make_fake_connector(ws, captured),
        )
        await stdin_send.aclose()
        await stdout_recv.aclose()
        assert code == 0
        assert ws.closed is True
        assert stderr.getvalue() == ""

    anyio.run(_scenario)


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("http://127.0.0.1:8000/acp", "ws://127.0.0.1:8000/acp"),
        ("https://agent.example.com/acp?tenant=acme", "wss://agent.example.com/acp?tenant=acme"),
        ("ws://localhost:9000/acp", "ws://localhost:9000/acp"),
        ("wss://agent.example.com/acp", "wss://agent.example.com/acp"),
    ],
)
def test_scheme_normalization(raw_url: str, expected_url: str) -> None:
    """Bridge normalizes http/https schemes to ws/wss and preserves ws/wss."""

    async def _scenario() -> None:
        stdin_send, stdin_recv = anyio.create_memory_object_stream[bytes](4)
        stdout_send, _ = anyio.create_memory_object_stream[bytes](4)
        ws = _FakeWebSocket()
        captured: dict[str, Any] = {}
        await stdin_send.aclose()

        code = await run_acp_ws_bridge(
            raw_url,
            stdin=_MemoryByteReceiveStream(stdin_recv),
            stdout=_MemoryByteSendStream(stdout_send),
            stderr=io.StringIO(),
            connect_fn=_make_fake_connector(ws, captured),
        )
        assert code == 0
        assert captured["url"] == expected_url

    anyio.run(_scenario)


def test_unsupported_scheme_and_invalid_max_message_bytes() -> None:
    """Bridge rejects unsupported URL schemes and non-positive max_message_bytes."""

    def _noop_connect(*_args: Any, **_kwargs: Any) -> Any:
        return None

    async def _scenario() -> None:
        with pytest.raises(ValueError, match="Unsupported ACP WebSocket URL scheme"):
            await run_acp_ws_bridge("ftp://agent.example.com/acp", connect_fn=_noop_connect)

        with pytest.raises(ValueError, match="max_message_bytes must be a positive integer"):
            await run_acp_ws_bridge("ws://agent.example.com/acp", max_message_bytes=0, connect_fn=_noop_connect)

    anyio.run(_scenario)


@pytest.mark.parametrize("is_async_provider", [False, True])
def test_auth_header_injection_from_token_provider(is_async_provider: bool) -> None:
    """Bridge resolves sync and async token_provider and merges with static headers."""

    def _sync_token() -> str:
        return "test-token-placeholder"

    async def _async_token() -> str:
        return "test-token-placeholder"

    async def _scenario() -> None:
        stdin_send, stdin_recv = anyio.create_memory_object_stream[bytes](4)
        stdout_send, _ = anyio.create_memory_object_stream[bytes](4)
        ws = _FakeWebSocket()
        captured: dict[str, Any] = {}
        await stdin_send.aclose()

        code = await run_acp_ws_bridge(
            "https://agent.example.com/acp",
            headers={"X-Tenant": "acme"},
            token_provider=_async_token if is_async_provider else _sync_token,
            header_name="X-Api-Auth",
            token_prefix="Token ",
            stdin=_MemoryByteReceiveStream(stdin_recv),
            stdout=_MemoryByteSendStream(stdout_send),
            stderr=io.StringIO(),
            connect_fn=_make_fake_connector(ws, captured),
        )
        assert code == 0
        assert captured["headers"] == {
            "X-Tenant": "acme",
            "X-Api-Auth": "Token test-token-placeholder",
        }

    anyio.run(_scenario)


@pytest.mark.parametrize("direction", ["stdin", "ws_text", "ws_bytes"])
def test_oversized_frames_return_error_without_polluting_stdout(direction: str) -> None:
    """Frames exceeding max_message_bytes exit 1 with diagnostic on stderr and empty stdout."""

    async def _scenario() -> None:
        stdin_send, stdin_recv = anyio.create_memory_object_stream[bytes](4)
        stdout_send, stdout_recv = anyio.create_memory_object_stream[bytes](4)
        stderr = io.StringIO()
        ws = _FakeWebSocket()
        captured: dict[str, Any] = {}

        if direction == "stdin":
            await stdin_send.send(b'{"payload":"' + b"x" * 128 + b'"}\n')
            await stdin_send.aclose()
        elif direction == "ws_text":
            await ws.push_from_server('{"payload":"' + "y" * 128 + '"}')
        else:
            await ws.push_from_server(b'{"payload":"' + b"z" * 128 + b'"}')

        code = await run_acp_ws_bridge(
            "ws://agent.local/acp",
            max_message_bytes=64,
            stdin=_MemoryByteReceiveStream(stdin_recv),
            stdout=_MemoryByteSendStream(stdout_send),
            stderr=stderr,
            connect_fn=_make_fake_connector(ws, captured),
        )
        await stdin_send.aclose()
        await stdout_send.aclose()
        stdout_items = [item async for item in stdout_recv]

        assert code == 1
        assert stdout_items == []
        assert "exceeded the bridge limit of 64 bytes" in stderr.getvalue()

    anyio.run(_scenario)


def test_missing_websockets_raises_missing_dependency_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocked websockets import raises MissingDependencyError with acp extra install hint."""
    monkeypatch.setitem(sys.modules, "websockets", None)

    with pytest.raises(MissingDependencyError) as exc_info:
        asyncio.run(run_acp_ws_bridge("ws://agent.local/acp"))

    assert exc_info.value.package == "websockets"
    assert exc_info.value.extra == "acp"
    assert "litestar-mcp[acp]" in str(exc_info.value)


def test_run_acp_bridge_catches_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synchronous run_acp_bridge returns 0 on KeyboardInterrupt."""

    def _raise_keyboard_interrupt(coro: Any) -> int:
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", _raise_keyboard_interrupt)
    assert run_acp_bridge("ws://agent.local/acp") == 0


def _make_acp_env(*, path: str = "/acp", host: str | None = None, port: int | None = None) -> LitestarEnv:
    plugin = LitestarACP(
        Agent(name="assistant", instructions="Be helpful."),
        config=ACPConfig(path=path),
        default_model=MockModelClient(),
    )
    app = Litestar(plugins=[plugin])
    return LitestarEnv(app_path="tests.unit.test_acp_bridge:app", app=app, cwd=Path.cwd(), host=host, port=port)


@pytest.mark.parametrize(
    ("subcommand", "extra_args", "expected_url"),
    [
        ("bridge", [], "http://127.0.0.1:8000/custom-acp"),
        ("bridge", ["--base-url", "https://api.example.com"], "https://api.example.com/custom-acp"),
        ("bridge", ["--endpoint", "wss://override.example.com/acp"], "wss://override.example.com/acp"),
        ("connect", ["wss://remote.example.com/acp"], "wss://remote.example.com/acp"),
    ],
)
def test_cli_bridge_and_connect_options_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
    extra_args: list[str],
    expected_url: str,
) -> None:
    """Litestar acp bridge and connect resolve URLs, headers, auth options, and max message size."""
    captured: dict[str, Any] = {}

    def _fake_run_acp_bridge(**kwargs: Any) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr("litestar_mcp.acp.bridge.run_acp_bridge", _fake_run_acp_bridge)
    monkeypatch.setenv("ACP_TEST_TOKEN", "test-token-placeholder")

    runner = CliRunner()
    env = _make_acp_env(path="/custom-acp")
    result = runner.invoke(
        acp_group,
        [
            subcommand,
            *extra_args,
            "--header",
            "X-Org: litestar",
            "--header",
            "X-Region: us",
            "--bearer-env",
            "ACP_TEST_TOKEN",
            "--header-name",
            "X-ACP-Auth",
            "--token-prefix",
            "Bearer ",
            "--max-message-size",
            "1048576",
        ],
        obj=env,
    )

    assert result.exit_code == 0, result.output
    assert captured["url"] == expected_url
    assert captured["headers"] == {"X-Org": "litestar", "X-Region": "us"}
    assert captured["header_name"] == "X-ACP-Auth"
    assert captured["token_prefix"] == "Bearer "
    assert captured["max_message_bytes"] == 1048576
    assert callable(captured["token_provider"])
    assert captured["token_provider"]() == "test-token-placeholder"


@pytest.mark.parametrize("subcommand", ["bridge", "connect"])
def test_cli_bearer_cmd_and_defaults(monkeypatch: pytest.MonkeyPatch, subcommand: str) -> None:
    """Litestar acp bridge and connect support --bearer-cmd and default max message size."""
    captured: dict[str, Any] = {}

    def _fake_run_acp_bridge(**kwargs: Any) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr("litestar_mcp.acp.bridge.run_acp_bridge", _fake_run_acp_bridge)
    cmd = f"{sys.executable} -c \"print('test-token-placeholder')\""
    args = [subcommand]
    if subcommand == "connect":
        args.append("ws://remote.local/acp")
    args.extend(["--bearer-cmd", cmd])

    runner = CliRunner()
    result = runner.invoke(acp_group, args, obj=_make_acp_env())
    assert result.exit_code == 0, result.output
    assert captured["max_message_bytes"] == DEFAULT_ACP_MAX_MESSAGE_BYTES
    assert captured["token_provider"]() == "test-token-placeholder"


@pytest.mark.parametrize(
    ("subcommand", "extra_args", "env_value", "expected_exit_code", "expected_error"),
    [
        (
            "bridge",
            ["--bearer-env", "ACP_TEST_TOKEN", "--bearer-cmd", "echo token"],
            "test-token-placeholder",
            2,
            "mutually exclusive",
        ),
        (
            "connect",
            ["ws://remote.local/acp", "--bearer-env", "ACP_TEST_TOKEN", "--bearer-cmd", "echo token"],
            "test-token-placeholder",
            2,
            "mutually exclusive",
        ),
        (
            "bridge",
            ["--header", "MalformedHeader"],
            None,
            2,
            "Name: value",
        ),
        (
            "connect",
            ["ws://remote.local/acp", "--header", ": empty-name"],
            None,
            2,
            "Header name cannot be empty",
        ),
        (
            "bridge",
            ["--bearer-env", "ACP_MISSING_TOKEN_VAR"],
            None,
            1,
            "not set",
        ),
        (
            "connect",
            ["ws://remote.local/acp", "--bearer-env", "ACP_NEWLINE_TOKEN"],
            "line1\nline2",
            1,
            "newline",
        ),
    ],
)
def test_cli_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
    extra_args: list[str],
    env_value: str | None,
    expected_exit_code: int,
    expected_error: str,
) -> None:
    """CLI commands reject conflicting bearer flags, bad headers, missing vars, and newline tokens."""

    def _invoke_provider_bridge(**kwargs: Any) -> int:
        provider = kwargs.get("token_provider")
        if provider is not None:
            provider()
        return 0

    monkeypatch.setattr("litestar_mcp.acp.bridge.run_acp_bridge", _invoke_provider_bridge)
    monkeypatch.delenv("ACP_MISSING_TOKEN_VAR", raising=False)
    if env_value is not None:
        monkeypatch.setenv("ACP_TEST_TOKEN", env_value)
        monkeypatch.setenv("ACP_NEWLINE_TOKEN", env_value)

    runner = CliRunner()
    result = runner.invoke(acp_group, [subcommand, *extra_args], obj=_make_acp_env())
    assert result.exit_code == expected_exit_code
    assert expected_error in result.output


def test_cli_missing_websockets_surfaces_click_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI converts MissingDependencyError into exit code 1 with litestar-mcp[acp] hint."""

    def _raise_missing(**kwargs: Any) -> int:
        del kwargs
        package = "websockets"
        raise MissingDependencyError(package, extra="acp")

    monkeypatch.setattr("litestar_mcp.acp.bridge.run_acp_bridge", _raise_missing)
    runner = CliRunner()
    result = runner.invoke(acp_group, ["connect", "ws://remote.local/acp"], obj=_make_acp_env())
    assert result.exit_code == 1
    assert "litestar-mcp[acp]" in result.output


@pytest.mark.anyio
@pytest.mark.parametrize("bad_token", ["line1\nline2", "line1\r\nX-Injected: yes"])
async def test_run_acp_ws_bridge_rejects_newline_tokens_from_programmatic_provider(bad_token: str) -> None:
    """run_acp_ws_bridge rejects tokens containing CR/LF characters before dialing WebSocket."""
    with pytest.raises(ValueError, match="newline"):
        await run_acp_ws_bridge(
            "ws://127.0.0.1:8000/acp",
            token_provider=lambda: bad_token,
            stdin=BridgeQueuedBytesSource(),
            stdout=BridgeBytesSink(),
            connect_fn=lambda *_a, **_kw: None,
        )

"""Unit and real-subprocess tests for `StdioServerCommandPolicy`, `validate_stdio_command`, and `StdioClientTransport`."""

import asyncio
import math
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from litestar_mcp.core.exceptions import BridgeMessageTooLargeError
from litestar_mcp.core.jsonrpc import METHOD_NOT_FOUND
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.providers import RemoteMCPClient
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport, MCPClientTransport
from litestar_mcp.mcp.transports.stdio import (
    StdioClientTransport,
    StdioServerCommandPolicy,
    validate_stdio_command,
)

_STUB_SERVER_SCRIPT = """
import json
import os
import signal
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
initialized_seen = False
observed_notifications = []
server_request_replies = []


def send(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


if mode == "ignore_sigterm":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "method" not in msg and "id" in msg:
        server_request_replies.append(msg)
        continue
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if "id" not in msg:
        observed_notifications.append(msg)
        if method == "notifications/initialized":
            initialized_seen = True
        continue

    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2025-11-25"),
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {},
                        "prompts": {},
                    },
                    "serverInfo": {"name": "stdio-stub", "version": "1.0.0"},
                    "echoClientInfo": params.get("clientInfo"),
                    "echoCapabilities": params.get("capabilities"),
                },
            }
        )
    elif method == "tools/list":
        cursor = params.get("cursor")
        if cursor is None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {"name": "add", "description": "Add numbers", "inputSchema": {"type": "object"}},
                            {"name": "greet", "description": "Greet user", "inputSchema": {"type": "object"}},
                        ],
                        "nextCursor": "page-2",
                    },
                }
            )
        else:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {"name": "env_dump", "description": "Dump env", "inputSchema": {"type": "object"}},
                            {"name": "state", "description": "Return state", "inputSchema": {"type": "object"}},
                        ],
                    },
                }
            )
    elif method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "add":
            total = arguments["left"] + arguments["right"]
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": {"sum": total}}})
        elif name == "greet":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "hello " + arguments["name"]}]},
                }
            )
        elif name == "tool_error":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "boom: " + arguments["reason"]}],
                    },
                }
            )
        elif name == "rpc_error":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32050, "message": "server exploded", "data": {"detail": "trace"}},
                }
            )
        elif name == "env_dump":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "structuredContent": {
                            "env": dict(os.environ),
                            "cwd": os.getcwd(),
                        }
                    },
                }
            )
        elif name == "state":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "structuredContent": {
                            "initialized": initialized_seen,
                            "notifications": observed_notifications,
                            "serverReplies": server_request_replies,
                        }
                    },
                }
            )
        elif name == "emit_notification":
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {"level": "info", "data": arguments.get("text", "hi")},
                }
            )
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": {"emitted": True}}})
        elif name == "server_ping_and_unknown":
            send({"jsonrpc": "2.0", "id": "srv-ping-1", "method": "ping"})
            send({"jsonrpc": "2.0", "id": "srv-unknown-2", "method": "sampling/createMessage", "params": {}})
            while len(server_request_replies) < 2:
                reply_line = sys.stdin.readline()
                if not reply_line:
                    break
                server_request_replies.append(json.loads(reply_line))
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"structuredContent": {"replies": server_request_replies}},
                }
            )
        elif name == "noisy_stderr":
            sys.stderr.write("PREFIX-" + ("X" * 100000) + "-TAIL-MARKER\\n")
            sys.stderr.flush()
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": {"noisy": True}}})
        elif name == "oversized_line":
            big = "A" * 512
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": {"pad": big}}})
        elif name == "oversized_unterminated":
            sys.stdout.write("B" * 512)
            sys.stdout.flush()
            time.sleep(5)
        elif name == "coalesced_pair":
            second_line = sys.stdin.readline()
            second_msg = json.loads(second_line)
            frame_one = json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": {"pad": "1" * 100}}},
                separators=(",", ":"),
            )
            frame_two = json.dumps(
                {"jsonrpc": "2.0", "id": second_msg["id"], "result": {"structuredContent": {"pad": "2" * 100}}},
                separators=(",", ":"),
            )
            sys.stdout.write(frame_two + "\\n" + frame_one + "\\n")
            sys.stdout.flush()
        elif name == "crash":
            sys.stderr.write("fatal-crash-diagnostic\\n")
            sys.stderr.flush()
            sys.exit(1)
        elif name == "hang":
            time.sleep(30)
        else:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown tool"}})
    elif method == "resources/list":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resources": [{"uri": "stub://status", "name": "status"}]},
            }
        )
    elif method == "resources/templates/list":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resourceTemplates": [{"uriTemplate": "stub://items/{id}", "name": "item"}]},
            }
        )
    elif method == "resources/read":
        uri = params.get("uri", "")
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": uri, "mimeType": "text/plain", "text": "body:" + uri}]},
            }
        )
    elif method == "prompts/list":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"prompts": [{"name": "summarize", "description": "Summarize"}]},
            }
        )
    elif method == "prompts/get":
        topic = (params.get("arguments") or {}).get("topic", "default")
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "messages": [{"role": "user", "content": {"type": "text", "text": "Prompt:" + topic}}],
                },
            }
        )
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown method"}})
"""


def _write_stub_script(tmp_path: Path) -> Path:
    """Write the stdio MCP stub server script into `tmp_path` and return its path."""
    script_path = tmp_path / "mcp_stdio_stub.py"
    script_path.write_text(_STUB_SERVER_SCRIPT, encoding="utf-8")
    return script_path


def test_stdio_transport_satisfies_protocols() -> None:
    """`StdioClientTransport` satisfies `MCPClientTransport`, `RemoteMCPClient`, and `BaseMCPClientTransport`."""
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    transport = StdioClientTransport(sys.executable, ("-u",), policy=policy)
    assert isinstance(transport, MCPClientTransport)
    assert isinstance(transport, RemoteMCPClient)
    assert isinstance(transport, BaseMCPClientTransport)
    assert transport.protocol_version == "2025-11-25"
    assert transport.tools == []
    assert transport.server_capabilities == {}
    assert transport.server_info == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_frame_bytes": 0},
        {"max_frame_bytes": -10},
        {"max_frame_bytes": True},
        {"max_frame_bytes": False},
        {"max_frame_bytes": 12.5},
        {"request_timeout": 0},
        {"request_timeout": -1.0},
        {"request_timeout": True},
        {"request_timeout": False},
        {"request_timeout": math.nan},
        {"request_timeout": math.inf},
        {"request_timeout": -math.inf},
        {"shutdown_timeout": 0},
        {"shutdown_timeout": -0.5},
        {"shutdown_timeout": True},
        {"shutdown_timeout": False},
        {"shutdown_timeout": math.nan},
        {"shutdown_timeout": math.inf},
        {"allowed_env_keys": ("",)},
        {"allowed_env_keys": ("BAD\x00KEY",)},
        {"allowed_env_keys": ("A=B",)},
    ],
)
def test_stdio_policy_rejects_invalid_values(kwargs: dict[str, Any]) -> None:
    """`StdioServerCommandPolicy` rejects booleans, non-positive, non-finite, and malformed fields."""
    with pytest.raises(ValueError):
        StdioServerCommandPolicy(**kwargs)


@pytest.mark.parametrize(
    ("command", "args", "policy", "expected_exc"),
    [
        ("python3", (), None, ValueError),
        ("", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("   ", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        (" python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("python3\x00", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("python3\nid", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("python3\rid", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("python3", ("ok", "bad\x00arg"), StdioServerCommandPolicy(allowed_commands=("python3",)), ValueError),
        ("python3", ("bad\narg",), StdioServerCommandPolicy(allowed_commands=("python3",)), ValueError),
        ("python3", ("bad\rarg",), StdioServerCommandPolicy(allowed_commands=("python3",)), ValueError),
        ("./python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("bin/python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("..\\python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("sub\\python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("..", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        (".", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("/usr/bin/../bin/python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("/usr/bin/./python3", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("/usr/bin/", (), StdioServerCommandPolicy(require_allowlist=False), ValueError),
        ("bash", (), StdioServerCommandPolicy(allowed_commands=("python3",)), ValueError),
        ("/opt/evil/python3", (), StdioServerCommandPolicy(allowed_commands=("python3",)), ValueError),
        ("python3", (), StdioServerCommandPolicy(allowed_commands=(sys.executable,)), ValueError),
        ("python3", (), StdioServerCommandPolicy(allowed_commands=("   ",)), ValueError),
        ("python3", "-u", StdioServerCommandPolicy(allowed_commands=("python3",)), TypeError),
        ("python3", (123,), StdioServerCommandPolicy(allowed_commands=("python3",)), TypeError),
    ],
)
def test_validate_stdio_command_rejects_unsafe_inputs(
    command: str,
    args: Any,
    policy: StdioServerCommandPolicy | None,
    expected_exc: type[Exception],
) -> None:
    """`validate_stdio_command` fails closed on missing allowlist, spoofed paths, traversal, and control breaks."""
    with pytest.raises(expected_exc):
        validate_stdio_command(command, args, policy=policy)


@pytest.mark.parametrize(
    ("command", "args", "policy"),
    [
        (sys.executable, ("-u", "server.py"), StdioServerCommandPolicy(allowed_commands=(sys.executable,))),
        ("python3", ("--version",), StdioServerCommandPolicy(allowed_commands=("python3",))),
        (sys.executable, (), StdioServerCommandPolicy(require_allowlist=False)),
    ],
)
def test_validate_stdio_command_accepts_allowlisted_inputs(
    command: str,
    args: tuple[str, ...],
    policy: StdioServerCommandPolicy,
) -> None:
    """`validate_stdio_command` accepts allowlisted exact paths, bare executable names, and opt-out policies."""
    validated_cmd, validated_args = validate_stdio_command(command, args, policy=policy)
    assert validated_cmd == command
    assert validated_args == args


@pytest.mark.parametrize(
    ("init_kwargs", "expected_exc"),
    [
        ({"cwd": "/opt/bad\x00dir"}, ValueError),
        ({"cwd": Path("/opt/bad\x00dir")}, ValueError),
        ({"cwd": ""}, ValueError),
        ({"cwd": 123}, TypeError),
        ({"env": {"BAD\x00KEY": "value"}}, ValueError),
        ({"env": {"KEY": "bad\x00value"}}, ValueError),
        ({"env": {"": "value"}}, ValueError),
        ({"env": {"A=B": "value"}}, ValueError),
        ({"env": {"KEY": 123}}, TypeError),
        ({"env": [("KEY", "VAL")]}, TypeError),
        ({"protocol_version": "   "}, ValueError),
        ({"notification_handler": "not-callable"}, TypeError),
    ],
)
def test_stdio_transport_init_rejects_invalid_options(
    init_kwargs: dict[str, Any],
    expected_exc: type[Exception],
) -> None:
    """`StdioClientTransport` validates `cwd`, `env`, `protocol_version`, and `notification_handler` fail-closed."""
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    with pytest.raises(expected_exc):
        StdioClientTransport(sys.executable, policy=policy, **init_kwargs)


def test_stdio_transport_rejects_invalid_policy_type() -> None:
    """`StdioClientTransport` and `validate_stdio_command` raise `TypeError` for non-policy objects."""
    bad_policy: Any = {"allowed_commands": (sys.executable,)}
    with pytest.raises(TypeError, match="StdioServerCommandPolicy"):
        validate_stdio_command(sys.executable, policy=bad_policy)
    with pytest.raises(TypeError, match="StdioServerCommandPolicy"):
        StdioClientTransport(sys.executable, policy=bad_policy)


def _canonical_dir(path_value: str | Path) -> str:
    """Resolve a filesystem path synchronously outside async test bodies."""
    return str(Path(path_value).resolve())


async def _assert_tools_and_error_surface(transport: StdioClientTransport) -> None:
    """Verify paginated tool discovery, cached `.tools`, structured/text results, and error paths."""
    tools = await transport.list_tools()
    assert [tool["name"] for tool in tools] == ["add", "greet", "env_dump", "state"]
    assert transport.tools == tools

    assert await transport.call_tool("add", {"left": 19, "right": 23}) == {"sum": 42}
    assert await transport.call_tool("greet", {"name": "Litestar"}) == "hello Litestar"

    with pytest.raises(MCPClientError, match="boom: bad-arg") as tool_err:
        await transport.call_tool("tool_error", {"reason": "bad-arg"})
    assert isinstance(tool_err.value.data, dict)
    assert tool_err.value.data.get("isError") is True

    with pytest.raises(MCPClientError, match="server exploded") as rpc_err:
        await transport.call_tool("rpc_error")
    assert rpc_err.value.code == -32050
    assert rpc_err.value.data == {"detail": "trace"}


async def _assert_resources_and_prompts_surface(transport: StdioClientTransport) -> None:
    """Verify static resources, templates, resource reads, prompt listing, and prompt rendering."""
    resources = await transport.list_resources()
    assert resources == [{"uri": "stub://status", "name": "status"}]
    templates = await transport.list_resource_templates()
    assert templates == [{"uriTemplate": "stub://items/{id}", "name": "item"}]
    read_res = await transport.read_resource("stub://status")
    assert read_res["contents"][0]["text"] == "body:stub://status"

    prompts = await transport.list_prompts()
    assert prompts == [{"name": "summarize", "description": "Summarize"}]
    prompt_res = await transport.get_prompt("summarize", {"topic": "stdio"})
    assert prompt_res["messages"][0]["content"]["text"] == "Prompt:stdio"
    default_prompt = await transport.get_prompt("summarize")
    assert default_prompt["messages"][0]["content"]["text"] == "Prompt:default"


@pytest.mark.asyncio
async def test_stdio_transport_end_to_end_rpc_notifications_and_server_requests(tmp_path: Path) -> None:
    """End-to-end real subprocess test covering handshake, all MCP primitives, notifications, and server requests."""
    script_path = _write_stub_script(tmp_path)
    expected_cwd = _canonical_dir(tmp_path)
    received_notifications: list[dict[str, Any]] = []

    async def on_notification(message: dict[str, Any]) -> None:
        received_notifications.append(message)

    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    transport = StdioClientTransport(
        sys.executable,
        ("-u", str(script_path)),
        cwd=tmp_path,
        policy=policy,
        client_info={"name": "test-client", "version": "0.1.0"},
        capabilities={"roots": {"listChanged": True}},
        notification_handler=on_notification,
    )

    async with transport:
        proc = transport._process
        assert proc is not None
        init_res = await transport.initialize()
        assert transport.protocol_version == "2025-11-25"
        assert transport.server_info == {"name": "stdio-stub", "version": "1.0.0"}
        assert "tools" in transport.server_capabilities
        assert init_res["echoClientInfo"] == {"name": "test-client", "version": "0.1.0"}
        assert init_res["echoCapabilities"] == {"roots": {"listChanged": True}}

        await _assert_tools_and_error_surface(transport)
        await _assert_resources_and_prompts_surface(transport)

        await transport.notify("notifications/roots/list_changed")
        assert await transport.call_tool("emit_notification", {"text": "ping-event"}) == {"emitted": True}
        assert len(received_notifications) == 1
        assert received_notifications[0]["method"] == "notifications/message"
        assert received_notifications[0]["params"]["data"] == "ping-event"

        ping_outcome = await transport.call_tool("server_ping_and_unknown")
        replies_by_id = {reply["id"]: reply for reply in ping_outcome["replies"]}
        assert replies_by_id["srv-ping-1"]["result"] == {}
        assert replies_by_id["srv-unknown-2"]["error"]["code"] == METHOD_NOT_FOUND

        env_info = await transport.call_tool("env_dump")
        assert _canonical_dir(env_info["cwd"]) == expected_cwd

        state = await transport.call_tool("state")
        assert state["initialized"] is True
        assert any(item["method"] == "notifications/roots/list_changed" for item in state["notifications"])

    assert proc.returncode == 0
    await transport.close()
    assert transport._process is None


@pytest.mark.asyncio
async def test_stdio_transport_reentrant_and_failing_notification_handlers(tmp_path: Path) -> None:
    """Re-entrant async notification handlers do not deadlock and raising handlers do not break the reader."""
    script_path = _write_stub_script(tmp_path)
    reentrant_tools: list[str] = []
    calls = 0

    async def handler(message: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            discovered = await transport.list_tools()
            reentrant_tools.extend(tool["name"] for tool in discovered)
            return
        msg = "simulated handler failure"
        raise RuntimeError(msg)

    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,), request_timeout=5.0)
    transport = StdioClientTransport(
        sys.executable,
        ("-u", str(script_path)),
        policy=policy,
        notification_handler=handler,
    )
    async with transport:
        await transport.initialize()
        await transport.call_tool("emit_notification", {"text": "first"})
        await asyncio.sleep(0.05)
        assert reentrant_tools == ["add", "greet", "env_dump", "state"]

        await transport.call_tool("emit_notification", {"text": "second"})
        assert await transport.call_tool("add", {"left": 1, "right": 2}) == {"sum": 3}


@pytest.mark.asyncio
async def test_stdio_transport_environment_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient host secret env vars are stripped while explicitly supplied `env` values reach the child."""
    script_path = _write_stub_script(tmp_path)
    monkeypatch.setenv("LITESTAR_MCP_HOST_SECRET", "test-token-placeholder")
    monkeypatch.setenv("LITESTAR_MCP_ALLOWED_HOST", "inherited-ok")

    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        allowed_env_keys=("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "LITESTAR_MCP_ALLOWED_HOST"),
    )
    transport = StdioClientTransport(
        sys.executable,
        ("-u", str(script_path)),
        env={"EXPLICIT_TOKEN": "test-token-placeholder"},
        policy=policy,
    )
    async with transport:
        await transport.initialize()
        env_info = await transport.call_tool("env_dump")
        child_env: dict[str, str] = env_info["env"]
        assert "LITESTAR_MCP_HOST_SECRET" not in child_env
        assert child_env.get("LITESTAR_MCP_ALLOWED_HOST") == "inherited-ok"
        assert child_env.get("EXPLICIT_TOKEN") == "test-token-placeholder"
        if "PATH" in os.environ:
            assert child_env.get("PATH") == os.environ["PATH"]


@pytest.mark.asyncio
async def test_stdio_transport_drains_noisy_stderr_with_bounded_tail(tmp_path: Path) -> None:
    """Heavy stderr output (>100 KiB) never deadlocks the child and is capped to an 8 KiB tail ring buffer."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,), request_timeout=10.0)
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    async with transport:
        await transport.initialize()
        result = await transport.call_tool("noisy_stderr")
        assert result == {"noisy": True}
        await asyncio.sleep(0.05)
        assert len(transport._stderr_tail) <= 8192
        assert "TAIL-MARKER" in transport._format_stderr_tail()
        assert "PREFIX-" not in transport._format_stderr_tail()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["oversized_line", "oversized_unterminated"])
async def test_stdio_transport_rejects_oversized_frames_and_terminates_child(
    tmp_path: Path,
    tool_name: str,
) -> None:
    """Single lines or unterminated buffers exceeding `max_frame_bytes=256` raise `BridgeMessageTooLargeError` and reap child."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        max_frame_bytes=256,
        request_timeout=5.0,
        shutdown_timeout=0.5,
    )
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    async with transport:
        proc = transport._process
        assert proc is not None
        with pytest.raises(BridgeMessageTooLargeError, match="256"):
            await transport.call_tool(tool_name)
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_stdio_transport_handles_coalesced_frames_and_out_of_order_multiplexing(tmp_path: Path) -> None:
    """Multiple valid frames coalesced in one chunk exceeding `max_frame_bytes` collectively succeed out of order."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        max_frame_bytes=256,
        request_timeout=5.0,
    )
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    async with transport:
        first_res, second_res = await asyncio.gather(
            transport.call_tool("coalesced_pair"),
            transport.call_tool("coalesced_pair"),
        )
        assert first_res == {"pad": "1" * 100}
        assert second_res == {"pad": "2" * 100}


@pytest.mark.asyncio
async def test_stdio_transport_fails_promptly_on_crash_with_stderr_tail(tmp_path: Path) -> None:
    """Early subprocess crash fails pending calls promptly with `MCPClientError`, exit code, and stderr tail."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        request_timeout=5.0,
        shutdown_timeout=0.5,
    )
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    async with transport:
        proc = transport._process
        assert proc is not None
        with pytest.raises(MCPClientError, match="fatal-crash-diagnostic") as exc_info:
            await transport.call_tool("crash")
        assert "exit code 1" in str(exc_info.value)
        with pytest.raises(MCPClientError, match="fatal-crash-diagnostic"):
            await transport.call_tool("add", {"left": 1, "right": 1})
    assert proc.returncode == 1


@pytest.mark.asyncio
async def test_stdio_transport_timeout_and_force_kill_clean_teardown(tmp_path: Path) -> None:
    """Hung requests time out promptly with `MCPClientError` and stubborn SIGTERM-ignoring children are force-killed."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        request_timeout=0.15,
        shutdown_timeout=0.1,
    )
    transport = StdioClientTransport(
        sys.executable,
        ("-u", str(script_path), "ignore_sigterm"),
        policy=policy,
    )
    async with transport:
        proc = transport._process
        assert proc is not None
        with pytest.raises(MCPClientError, match="timed out"):
            await transport.call_tool("hang")
        assert transport._pending == {}
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_stdio_transport_missing_binary_raises_client_error(tmp_path: Path) -> None:
    """Spawning a nonexistent allowlisted binary raises `MCPClientError` cleanly."""
    missing = str(tmp_path / "does-not-exist-mcp-bin")
    policy = StdioServerCommandPolicy(allowed_commands=(missing,))
    transport = StdioClientTransport(missing, policy=policy)
    with pytest.raises(MCPClientError, match="Failed to start stdio MCP server"):
        async with transport:
            pass


@pytest.mark.asyncio
async def test_stdio_transport_sync_notification_handler_and_lazy_open(tmp_path: Path) -> None:
    """Sync notification handlers (including failing ones) work cleanly with lazy open and explicit `close()`."""
    script_path = _write_stub_script(tmp_path)
    seen: list[str] = []

    def sync_handler(message: dict[str, Any]) -> None:
        text = str(message.get("params", {}).get("data", ""))
        seen.append(text)
        if text == "raise-me":
            msg = "sync handler boom"
            raise RuntimeError(msg)

    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    transport = StdioClientTransport(
        sys.executable,
        ("-u", str(script_path)),
        policy=policy,
        notification_handler=sync_handler,
    )
    proc_initially_none = transport._process is None
    assert proc_initially_none
    try:
        await transport.initialize()
        await transport.call_tool("emit_notification", {"text": "first-sync"})
        await transport.call_tool("emit_notification", {"text": "raise-me"})
        assert await transport.call_tool("add", {"left": 2, "right": 3}) == {"sum": 5}
        assert seen == ["first-sync", "raise-me"]
        proc = transport._process
        assert proc is not None
    finally:
        await transport.close()
    assert proc.returncode == 0


@pytest.mark.asyncio
async def test_stdio_transport_close_and_cancel_fail_inflight_and_reap_process(tmp_path: Path) -> None:
    """Explicit `close()` fails in-flight requests with `MCPClientError` and task cancellation still reaps the child."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(
        allowed_commands=(sys.executable,),
        request_timeout=10.0,
        shutdown_timeout=0.2,
    )
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    await transport.__aenter__()
    proc = transport._process
    assert proc is not None
    inflight = asyncio.create_task(transport.call_tool("hang"))
    await asyncio.sleep(0.05)
    await transport.close()
    with pytest.raises(MCPClientError, match="closed"):
        await inflight
    assert proc.returncode is not None

    transport_two = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    captured_proc: list[asyncio.subprocess.Process] = []

    async def worker() -> None:
        async with transport_two:
            assert transport_two._process is not None
            captured_proc.append(transport_two._process)
            await transport_two.call_tool("hang")

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(captured_proc) == 1
    assert captured_proc[0].returncode is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"allowed_commands": "python3"},
        {"allowed_commands": b"python3"},
        {"allowed_env_keys": "PATH"},
        {"allowed_env_keys": b"PATH"},
    ],
)
def test_stdio_policy_rejects_bare_string_and_bytes_allowlists(kwargs: dict[str, Any]) -> None:
    """`StdioServerCommandPolicy` rejects bare `str` or `bytes` for sequence allowlist fields."""
    with pytest.raises(TypeError):
        StdioServerCommandPolicy(**kwargs)


@pytest.mark.parametrize(
    "env_key",
    [
        "PATH",
        "path",
        "IFS",
        "BASH_ENV",
        "ENV",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
        "CLASSPATH",
        "LD_PRELOAD",
        "ld_library_path",
        "DYLD_INSERT_LIBRARIES",
        "dyld_library_path",
    ],
)
def test_stdio_transport_blocks_dangerous_explicit_env_keys(env_key: str) -> None:
    """`StdioClientTransport` rejects path, loader, and startup env override keys case-insensitively."""
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    with pytest.raises(ValueError, match="not permitted"):
        StdioClientTransport(sys.executable, policy=policy, env={env_key: "injected"})


@pytest.mark.asyncio
async def test_stdio_transport_resolves_bare_command_from_host_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare commands resolve via host `PATH` before `allowed_env_keys` strips `PATH` from the child env."""
    script_path = _write_stub_script(tmp_path)
    bare_cmd = Path(sys.executable).name
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))
    policy = StdioServerCommandPolicy(allowed_commands=(bare_cmd,), allowed_env_keys=())
    transport = StdioClientTransport(bare_cmd, ("-u", str(script_path)), policy=policy)
    async with transport:
        await transport.initialize()
        env_info = await transport.call_tool("env_dump")
        assert "PATH" not in env_info["env"]


@pytest.mark.asyncio
async def test_stdio_transport_server_request_does_not_deadlock_when_write_lock_held(tmp_path: Path) -> None:
    """`_handle_server_request` schedules reply writes asynchronously so reader loop never blocks on `_write_lock`."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,))
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    async with transport:
        await transport.initialize()
        proc = transport._process
        assert proc is not None
        async with transport._write_lock:
            await asyncio.wait_for(
                transport._handle_server_request(proc, {"jsonrpc": "2.0", "id": "srv-lock-1", "method": "ping"}),
                timeout=1.0,
            )
        await asyncio.sleep(0.05)
        state = await transport.call_tool("state")
        assert {"jsonrpc": "2.0", "id": "srv-lock-1", "result": {}} in state["serverReplies"]


@pytest.mark.asyncio
async def test_stdio_transport_concurrent_close_during_start_aborts_and_reaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`close()` called concurrently while `create_subprocess_exec` is in flight terminates the new child."""
    script_path = _write_stub_script(tmp_path)
    policy = StdioServerCommandPolicy(allowed_commands=(sys.executable,), shutdown_timeout=0.5)
    transport = StdioClientTransport(sys.executable, ("-u", str(script_path)), policy=policy)
    real_spawn = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def _racing_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real_spawn(*args, **kwargs)
        spawned.append(proc)
        await transport.close()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _racing_spawn)
    with pytest.raises(MCPClientError, match="closed while starting"):
        async with transport:
            pass
    assert len(spawned) == 1
    assert spawned[0].returncode is not None
    assert transport._process is None

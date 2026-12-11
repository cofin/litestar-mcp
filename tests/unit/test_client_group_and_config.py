"""Unit tests for `ClientGroup` aggregation and fail-closed `mcpServers` configuration loading."""

import ast
import asyncio
import logging
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from typing_extensions import Self

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.content import MCPToolResult
from litestar_mcp.mcp.providers import RemoteMCPClient
from litestar_mcp.mcp.proxy import create_proxy
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transports.base import BaseMCPClientTransport, MCPClientTransport
from litestar_mcp.mcp.transports.config_loader import (
    MCPClientConfigPolicy,
    MCPClientServerConfig,
    MCPServersConfig,
    build_transports_from_config,
    load_client_group,
    load_mcp_servers_config,
)
from litestar_mcp.mcp.transports.group import ClientGroup, ToolNamespaceCollisionError
from litestar_mcp.mcp.transports.legacy_sse import LegacySSEClientTransport
from litestar_mcp.mcp.transports.oauth import OAuthClientConfig, OAuthClientProvider
from litestar_mcp.mcp.transports.stdio import StdioClientTransport, StdioServerCommandPolicy
from litestar_mcp.mcp.transports.streamable_http import StreamableHTTPTransport


class _FakeTransport(BaseMCPClientTransport):
    """In-memory `MCPClientTransport` double recording calls, lifecycle events, and notifications."""

    def __init__(
        self,
        *,
        protocol_version: str = "2026-07-28",
        capabilities: dict[str, Any] | None = None,
        server_info: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        resources: list[dict[str, Any]] | None = None,
        templates: list[dict[str, Any]] | None = None,
        prompts: list[dict[str, Any]] | None = None,
        tool_results: dict[str, dict[str, Any]] | None = None,
        resource_contents: dict[str, dict[str, Any]] | None = None,
        prompt_results: dict[str, dict[str, Any]] | None = None,
        enter_error: Exception | None = None,
        close_error: Exception | None = None,
        init_started: asyncio.Event | None = None,
        init_release: asyncio.Event | None = None,
        event_log: list[str] | None = None,
        label: str = "server",
    ) -> None:
        super().__init__(protocol_version=protocol_version)
        self._init_caps = capabilities or {"tools": {}}
        self._init_info = server_info or {"name": label, "version": "1.0.0"}
        self._tool_items = tools or []
        self._resource_items = resources or []
        self._template_items = templates or []
        self._prompt_items = prompts or []
        self._tool_results = tool_results or {}
        self._resource_contents = resource_contents or {}
        self._prompt_results = prompt_results or {}
        self._enter_error = enter_error
        self._close_error = close_error
        self._init_started = init_started
        self._init_release = init_release
        self._event_log = event_log
        self._label = label
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.notifications: list[tuple[str, dict[str, Any] | None]] = []
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> Self:
        if self._event_log is not None:
            self._event_log.append(f"enter:{self._label}")
        if self._enter_error is not None:
            raise self._enter_error
        self.entered = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        self.closed = True
        if self._event_log is not None:
            self._event_log.append(f"close:{self._label}")
        if self._close_error is not None:
            raise self._close_error

    async def initialize(self, *, capabilities: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if self._init_started is not None:
            self._init_started.set()
        if self._init_release is not None:
            await self._init_release.wait()
        self.server_capabilities = dict(self._init_caps)
        self.server_info = dict(self._init_info)
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": dict(self._init_caps),
            "serverInfo": dict(self._init_info),
        }

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.notifications.append((method, dict(params) if params is not None else None))

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params) if params is not None else {}
        self.calls.append((method, payload))
        result: dict[str, Any]
        if method == "tools/list":
            result = {"tools": list(self._tool_items)}
        elif method == "tools/call":
            name = payload["name"]
            result = (
                dict(self._tool_results[name])
                if name in self._tool_results
                else {"content": [{"type": "text", "text": f"{self._label}:{name}:{payload.get('arguments', {})}"}]}
            )
        elif method == "resources/list":
            result = {"resources": list(self._resource_items)}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": list(self._template_items)}
        elif method == "resources/read":
            uri = payload["uri"]
            result = (
                dict(self._resource_contents[uri])
                if uri in self._resource_contents
                else {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"{self._label}:{uri}"}]}
            )
        elif method == "prompts/list":
            result = {"prompts": list(self._prompt_items)}
        elif method == "prompts/get":
            name = payload["name"]
            result = (
                dict(self._prompt_results[name])
                if name in self._prompt_results
                else {
                    "messages": [
                        {
                            "role": "user",
                            "content": {
                                "type": "text",
                                "text": f"{self._label}:{name}:{payload.get('arguments', {})}",
                            },
                        }
                    ]
                }
            )
        else:
            msg = f"Unsupported fake method: {method}"
            raise MCPClientError(msg, code=METHOD_NOT_FOUND)
        return result


def _build_in_process_server(label: str) -> MCP:
    """Build a live in-process Litestar `MCP` server exposing tools, resources, templates, and prompts."""
    server = MCP(f"server-{label}")

    @server.tool("ping", output_schema=True)
    async def ping(value: str) -> dict[str, Any]:
        """Return a structured echo payload tagged with this server label."""
        return {"server": label, "value": value}

    @server.tool("fail_soft")
    async def fail_soft(reason: str) -> MCPToolResult:
        """Return an MCP `isError: true` payload to test raw vs extracted tool results."""
        return MCPToolResult(
            content=[{"type": "text", "text": f"{label} failed: {reason}"}],
            is_error=True,
        )

    @server.resource("demo://status", name="status", mime_type="application/json")
    async def status_resource() -> dict[str, Any]:
        """Return static status JSON for this server."""
        return {"server": label, "ok": True}

    @server.resource("demo://items/{item_id}", name="item_detail", mime_type="text/plain")
    async def item_detail(item_id: str) -> str:
        """Return plain text for a templated resource item."""
        return f"{label}:item:{item_id}"

    @server.prompt("greet")
    async def greet(who: str) -> list[dict[str, Any]]:
        """Render a greeting prompt tagged with this server label."""
        return [{"role": "user", "content": {"type": "text", "text": f"{label} greets {who}"}}]

    return server


def _permissive_policy() -> MCPClientConfigPolicy:
    """Return an explicit allowlisted policy permitting HTTP, SSE, and stdio entries."""
    return MCPClientConfigPolicy(
        allow_http=True,
        allow_sse=True,
        allow_stdio=True,
        url_policy=OutboundURLPolicy(
            allowed_hosts=("api.example.com", "legacy.example.com"),
            require_host_allowlist=True,
            allow_insecure_http=False,
            allow_private_networks=False,
        ),
        stdio_policy=StdioServerCommandPolicy(
            allowed_commands=(sys.executable, "uvx"),
            require_allowlist=True,
        ),
    )


def test_client_group_satisfies_protocols_and_empty_group_defaults() -> None:
    """`ClientGroup` satisfies `MCPClientTransport` and `RemoteMCPClient` and protects internal maps."""
    alpha = _FakeTransport(label="alpha", protocol_version="2025-11-25")
    group = ClientGroup({"alpha": alpha})
    assert isinstance(group, MCPClientTransport)
    assert isinstance(group, RemoteMCPClient)
    assert group.protocol_version == "2025-11-25"
    assert group.server_capabilities == {}
    assert group.server_info == {}
    assert group.tools == []

    clients_copy = group.clients
    clients_copy["mutated"] = alpha
    assert list(group.clients.keys()) == ["alpha"]

    empty_group = ClientGroup({})
    assert empty_group.protocol_version == "2026-07-28"
    assert empty_group.clients == {}


@pytest.mark.asyncio
async def test_client_group_empty_lifecycle_and_direct_list_requests() -> None:
    """Empty `ClientGroup` handles `initialize`, `notify`, `close`, and all `request` list methods cleanly."""
    empty_group = ClientGroup({})
    assert await empty_group.initialize() == {}
    await empty_group.notify("notifications/roots/list_changed")
    assert await empty_group.request("tools/list") == {"tools": []}
    assert await empty_group.request("resources/list") == {"resources": []}
    assert await empty_group.request("resources/templates/list") == {"resourceTemplates": []}
    assert await empty_group.request("prompts/list") == {"prompts": []}
    await empty_group.close()

    unentered = _FakeTransport(label="lazy")
    lazy_group = ClientGroup({"lazy": unentered})
    await lazy_group.close()
    assert unentered.closed is True


@pytest.mark.parametrize(
    ("bad_clients", "separator", "strict", "exc_type"),
    [
        (["not-a-mapping"], "_", True, TypeError),
        ({"ok": object()}, "_", True, TypeError),
        ({"": _FakeTransport()}, "_", True, ValueError),
        ({"_leading": _FakeTransport()}, "_", True, ValueError),
        ({"-leading": _FakeTransport()}, "_", True, ValueError),
        ({"has space": _FakeTransport()}, "_", True, ValueError),
        ({"has/slash": _FakeTransport()}, "_", True, ValueError),
        ({"a" * 65: _FakeTransport()}, "_", True, ValueError),
        ({"alpha": _FakeTransport()}, "", True, ValueError),
        ({"alpha": _FakeTransport()}, " ", True, ValueError),
        ({"alpha": _FakeTransport()}, "_\t", True, ValueError),
        ({"alpha": _FakeTransport()}, "_\n", True, ValueError),
        ({"alpha": _FakeTransport()}, "_", "yes", TypeError),
    ],
)
def test_client_group_constructor_validation(
    bad_clients: Any,
    separator: Any,
    strict: Any,
    exc_type: type[Exception],
) -> None:
    """`ClientGroup` rejects invalid server names, separators, non-transport clients, and bad flags."""
    with pytest.raises(exc_type):
        ClientGroup(bad_clients, separator=separator, strict_collisions=strict)


@pytest.mark.asyncio
async def test_client_group_live_in_process_aggregation_and_proxy_compatibility() -> None:
    """`ClientGroup` aggregates two live `StreamableHTTPTransport` servers and works behind `create_proxy`."""
    alpha_server = _build_in_process_server("alpha")
    beta_server = _build_in_process_server("beta")
    alpha_transport = StreamableHTTPTransport(
        "https://alpha.test/mcp",
        transport=ASGIStreamingTransport(alpha_server.app),
    )
    beta_transport = StreamableHTTPTransport(
        "https://beta.test/mcp",
        transport=ASGIStreamingTransport(beta_server.app),
    )

    group = ClientGroup({"alpha": alpha_transport, "beta": beta_transport})
    async with group:
        init_results = await group.initialize()
        assert set(init_results.keys()) == {"alpha", "beta"}
        assert set(group.server_capabilities.keys()) == {"alpha", "beta"}
        assert set(group.server_info.keys()) == {"alpha", "beta"}
        assert group.protocol_version == "2026-07-28"

        tools = await group.list_tools()
        assert {tool["name"] for tool in tools} == {
            "alpha_ping",
            "alpha_fail_soft",
            "beta_ping",
            "beta_fail_soft",
        }
        assert {tool["name"] for tool in group.tools} == {tool["name"] for tool in tools}

        assert await group.call_tool("alpha_ping", {"value": "hi"}) == {"server": "alpha", "value": "hi"}
        assert await group.call_tool("beta_ping", {"value": "yo"}) == {"server": "beta", "value": "yo"}

        with pytest.raises(MCPClientError, match="alpha failed: bad input"):
            await group.call_tool("alpha_fail_soft", {"reason": "bad input"})

        raw_error_result = await group.request(
            "tools/call",
            {"name": "alpha_fail_soft", "arguments": {"reason": "raw check"}},
        )
        assert raw_error_result["isError"] is True
        assert raw_error_result["content"][0]["text"] == "alpha failed: raw check"

        raw_structured_result = await group.request(
            "tools/call",
            {"name": "beta_ping", "arguments": {"value": "structured"}},
        )
        assert raw_structured_result["structuredContent"] == {"server": "beta", "value": "structured"}

        resources = await group.list_resources()
        assert {"demo://alpha/status", "demo://beta/status"} <= {res["uri"] for res in resources}
        alpha_status = await group.read_resource("demo://alpha/status")
        assert decode_json(alpha_status["contents"][0]["text"]) == {"server": "alpha", "ok": True}

        templates = await group.list_resource_templates()
        assert {tpl["uriTemplate"] for tpl in templates} == {
            "demo://alpha/items/{item_id}",
            "demo://beta/items/{item_id}",
        }
        beta_item = await group.read_resource("demo://beta/items/42")
        assert beta_item["contents"][0]["text"] == "beta:item:42"

        prompts = await group.list_prompts()
        assert {prompt["name"] for prompt in prompts} == {"alpha_greet", "beta_greet"}
        rendered = await group.get_prompt("beta_greet", {"who": "Cody"})
        assert rendered["messages"][0]["content"]["text"] == "beta greets Cody"

        proxy = create_proxy(group, name="aggregated")
        proxy_tools = await proxy.list_tools()
        assert {tool.name for tool in proxy_tools} == {
            "alpha_ping",
            "alpha_fail_soft",
            "beta_ping",
            "beta_fail_soft",
        }
        proxy_call = await proxy.call_tool("alpha_ping", {"value": "via-proxy"})
        assert proxy_call["structuredContent"] == {"server": "alpha", "value": "via-proxy"}
        proxy_err = await proxy.call_tool("beta_fail_soft", {"reason": "proxy-err"})
        assert proxy_err["isError"] is True
        proxy_res = await proxy.read_resource("demo://alpha/items/99")
        assert proxy_res["contents"][0]["text"] == "alpha:item:99"
        proxy_prompt = await proxy.get_prompt("alpha_greet", {"who": "Proxy"})
        assert proxy_prompt["messages"][0]["content"]["text"] == "alpha greets Proxy"


@pytest.mark.asyncio
async def test_client_group_concurrent_initialize_and_notify_broadcast() -> None:
    """`initialize()` runs concurrently across child transports and `notify()` broadcasts to every child."""
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    first = _FakeTransport(label="one", init_started=first_started, init_release=second_started)
    second = _FakeTransport(label="two", init_started=second_started, init_release=first_started)
    group = ClientGroup({"one": first, "two": second})

    init_out = await asyncio.wait_for(group.initialize(capabilities={"roots": {}}), timeout=2.0)
    assert set(init_out.keys()) == {"one", "two"}
    assert group.server_info["one"]["name"] == "one"
    assert group.server_info["two"]["name"] == "two"

    await group.notify("notifications/roots/list_changed", {"source": "test"})
    assert first.notifications == [("notifications/roots/list_changed", {"source": "test"})]
    assert second.notifications == [("notifications/roots/list_changed", {"source": "test"})]


@pytest.mark.asyncio
async def test_client_group_auto_populates_once_and_round_trips_schemeless_and_file_uris() -> None:
    """Route resolution auto-lists once, rejects unknown keys, and unwraps schemeless and triple-slash URIs."""
    alpha = _FakeTransport(
        label="alpha",
        tools=[{"name": "echo", "description": "Echo"}],
        resources=[
            {"uri": "docs/readme.md", "name": "readme"},
            {"uri": "file:///etc/config.json", "name": "cfg"},
        ],
        templates=[
            {"uriTemplate": "notes/{slug}", "name": "note"},
            {"uriTemplate": "file:///data/{filename}", "name": "datafile"},
        ],
        prompts=[{"name": "review", "description": "Review"}],
    )
    group = ClientGroup({"alpha": alpha})

    tool_result = await group.call_tool("alpha_echo", {"msg": "hi"})
    assert tool_result == "alpha:echo:{'msg': 'hi'}"
    with pytest.raises(MCPClientError, match="Unknown tool") as unknown_tool_exc:
        await group.call_tool("alpha_missing")
    assert unknown_tool_exc.value.code == INVALID_PARAMS
    assert sum(1 for method, _ in alpha.calls if method == "tools/list") == 1

    prompt_result = await group.get_prompt("alpha_review", {"lang": "py"})
    assert prompt_result["messages"][0]["content"]["text"] == "alpha:review:{'lang': 'py'}"
    with pytest.raises(MCPClientError, match="Unknown prompt"):
        await group.get_prompt("alpha_unknown_prompt")
    assert sum(1 for method, _ in alpha.calls if method == "prompts/list") == 1

    schemeless_static = await group.read_resource("mcp-group://alpha/docs/readme.md")
    assert schemeless_static["contents"][0]["uri"] == "docs/readme.md"
    assert sum(1 for method, _ in alpha.calls if method == "resources/templates/list") == 0

    file_static = await group.read_resource("file://alpha//etc/config.json")
    assert file_static["contents"][0]["uri"] == "file:///etc/config.json"

    schemeless_tpl = await group.read_resource("mcp-group://alpha/notes/getting-started")
    assert schemeless_tpl["contents"][0]["uri"] == "notes/getting-started"

    file_tpl = await group.read_resource("file://alpha//data/report.csv")
    assert file_tpl["contents"][0]["uri"] == "file:///data/report.csv"

    with pytest.raises(MCPClientError, match="Unknown resource"):
        await group.read_resource("mcp-group://alpha/nonexistent/path")
    assert sum(1 for method, _ in alpha.calls if method == "resources/list") == 1
    assert sum(1 for method, _ in alpha.calls if method == "resources/templates/list") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "expected_code"),
    [
        ("sampling/createMessage", {}, METHOD_NOT_FOUND),
        ("tools/call", {}, INVALID_PARAMS),
        ("resources/read", {"uri": ""}, INVALID_PARAMS),
        ("prompts/get", {"name": 123}, INVALID_PARAMS),
    ],
)
async def test_client_group_request_rejects_unsupported_methods_and_bad_params(
    method: str,
    params: dict[str, Any],
    expected_code: int,
) -> None:
    """`ClientGroup.request` raises `MCPClientError` for unsupported methods and invalid routing params."""
    group = ClientGroup({"alpha": _FakeTransport(label="alpha")})
    with pytest.raises(MCPClientError) as exc_info:
        await group.request(method, params)
    assert exc_info.value.code == expected_code


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "prompt"])
async def test_client_group_cross_boundary_collision_strict_and_non_strict(
    kind: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Server `'a'` + `'b_c'` colliding with `'a_b'` + `'c'` raises under strict mode and warns when relaxed."""
    server_a = _FakeTransport(
        label="a",
        tools=[{"name": "b_c"}] if kind == "tool" else [],
        prompts=[{"name": "b_c"}] if kind == "prompt" else [],
    )
    server_ab = _FakeTransport(
        label="a_b",
        tools=[{"name": "c"}] if kind == "tool" else [],
        prompts=[{"name": "c"}] if kind == "prompt" else [],
    )

    strict_group = ClientGroup({"a": server_a, "a_b": server_ab}, strict_collisions=True)
    with pytest.raises(ToolNamespaceCollisionError) as exc_info:
        if kind == "tool":
            await strict_group.list_tools()
        else:
            await strict_group.list_prompts()
    assert isinstance(exc_info.value, LitestarMCPError)
    assert isinstance(exc_info.value, ValueError)
    detail = str(exc_info.value)
    assert "a_b_c" in detail
    assert "('a', 'b_c')" in detail
    assert "('a_b', 'c')" in detail
    assert strict_group.tools == []

    relaxed_group = ClientGroup({"a": server_a, "a_b": server_ab}, strict_collisions=False)
    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.transports.group"):
        if kind == "tool":
            listed = await relaxed_group.list_tools()
            assert [item["name"] for item in listed] == ["a_b_c"]
            called = await relaxed_group.call_tool("a_b_c", {"k": "v"})
            assert called == "a:b_c:{'k': 'v'}"
        else:
            listed = await relaxed_group.list_prompts()
            assert [item["name"] for item in listed] == ["a_b_c"]
            rendered = await relaxed_group.get_prompt("a_b_c", {"k": "v"})
            assert rendered["messages"][0]["content"]["text"] == "a:b_c:{'k': 'v'}"
    assert any("a_b_c" in record.message for record in caplog.records)

    disambiguated = ClientGroup({"a": server_a, "a_b": server_ab}, separator="::", strict_collisions=True)
    if kind == "tool":
        names = [item["name"] for item in await disambiguated.list_tools()]
    else:
        names = [item["name"] for item in await disambiguated.list_prompts()]
    assert names == ["a::b_c", "a_b::c"]


@pytest.mark.asyncio
async def test_client_group_resource_and_template_uri_collision_detection() -> None:
    """`ClientGroup` catches resource and template URI collisions including schemeless vs `mcp-group://`."""
    colliding = _FakeTransport(
        label="a",
        resources=[
            {"uri": "mcp-group://doc", "name": "explicit"},
            {"uri": "doc", "name": "schemeless"},
        ],
        templates=[
            {"uriTemplate": "mcp-group://items/{id}", "name": "explicit_tpl"},
            {"uriTemplate": "items/{id}", "name": "schemeless_tpl"},
        ],
    )
    strict_group = ClientGroup({"a": colliding}, strict_collisions=True)
    with pytest.raises(ToolNamespaceCollisionError, match="mcp-group://a/doc"):
        await strict_group.list_resources()
    with pytest.raises(ToolNamespaceCollisionError, match="mcp-group://a/items/\\{id\\}"):
        await strict_group.list_resource_templates()


@pytest.mark.asyncio
async def test_client_group_aenter_rollback_and_close_resilience() -> None:
    """`__aenter__` rolls back opened children on failure and `close()` closes every child even if one raises."""
    events: list[str] = []
    first = _FakeTransport(label="first", event_log=events)
    second = _FakeTransport(label="second", event_log=events, close_error=RuntimeError("rollback boom"))
    third = _FakeTransport(label="third", event_log=events, enter_error=RuntimeError("connect failed"))

    failing_group = ClientGroup({"first": first, "second": second, "third": third})
    with pytest.raises(RuntimeError, match="connect failed"):
        async with failing_group:
            pass
    assert events == ["enter:first", "enter:second", "enter:third", "close:second", "close:first"]
    assert first.closed is True
    assert second.closed is True
    assert third.closed is False

    close_events: list[str] = []
    child_a = _FakeTransport(label="a", event_log=close_events)
    child_b = _FakeTransport(label="b", event_log=close_events, close_error=RuntimeError("teardown failed"))
    child_c = _FakeTransport(label="c", event_log=close_events)
    group = ClientGroup({"a": child_a, "b": child_b, "c": child_c})
    async with group:
        pass
    assert close_events == ["enter:a", "enter:b", "enter:c", "close:c", "close:b", "close:a"]
    assert child_a.closed is True
    assert child_b.closed is True
    assert child_c.closed is True


@pytest.mark.asyncio
async def test_client_group_close_shields_children_under_cancellation() -> None:
    """`ClientGroup.close()` completes async child teardown inside a shielded cancel scope."""
    finished_close = False

    class _SlowCloseTransport(_FakeTransport):
        async def close(self) -> None:
            nonlocal finished_close
            await asyncio.sleep(0.02)
            finished_close = True
            self.closed = True

    child = _SlowCloseTransport(label="slow")
    group = ClientGroup({"slow": child})
    started = asyncio.Event()

    async def _runner() -> None:
        async with group:
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(_runner())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished_close is True
    assert child.closed is True


@pytest.mark.parametrize(
    "config_dict",
    [
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp"}}},
        {"mcpServers": {"legacy": {"type": "sse", "url": "https://legacy.example.com/sse"}}},
        {"mcpServers": {"local": {"command": sys.executable, "args": ["-u", "server.py"]}}},
    ],
)
def test_load_mcp_servers_config_fails_closed_by_default(config_dict: dict[str, Any]) -> None:
    """Default `MCPClientConfigPolicy()` denies HTTP, SSE, and stdio server entries."""
    with pytest.raises(ValueError, match="disallowed by policy"):
        load_mcp_servers_config(config_dict)


def test_load_mcp_servers_config_nested_url_and_stdio_policies_fail_closed() -> None:
    """Enabling a transport still enforces fail-closed `OutboundURLPolicy` and `StdioServerCommandPolicy`."""
    with pytest.raises(URLPolicyError, match="allowed_hosts is empty"):
        load_mcp_servers_config(
            {"mcpServers": {"api": {"url": "https://api.example.com/mcp"}}},
            policy=MCPClientConfigPolicy(allow_http=True),
        )
    with pytest.raises(URLPolicyError, match=r"disallowed IP address|allowed_hosts|https"):
        load_mcp_servers_config(
            {"mcpServers": {"api": {"url": "http://127.0.0.1:8000/mcp"}}},
            policy=MCPClientConfigPolicy(
                allow_http=True,
                url_policy=OutboundURLPolicy(allowed_hosts=("127.0.0.1",)),
            ),
        )
    with pytest.raises(ValueError, match="allowed_commands is empty"):
        load_mcp_servers_config(
            {"mcpServers": {"local": {"command": "python3"}}},
            policy=MCPClientConfigPolicy(allow_stdio=True),
        )


def test_load_mcp_servers_config_enforces_size_and_server_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`max_config_bytes` rejects oversized str, bytes, and `Path` (before opening), and `max_servers` caps count."""
    policy = MCPClientConfigPolicy(
        allow_http=True,
        url_policy=OutboundURLPolicy(allowed_hosts=("api.example.com",)),
        max_config_bytes=64,
        max_servers=2,
    )
    oversized_json = '{"mcpServers": {"api": {"url": "https://api.example.com/very/long/path/mcp"}}}'
    assert len(oversized_json.encode("utf-8")) > 64

    with pytest.raises(ValueError, match="max_config_bytes"):
        load_mcp_servers_config(oversized_json, policy=policy)
    with pytest.raises(ValueError, match="max_config_bytes"):
        load_mcp_servers_config(oversized_json.encode("utf-8"), policy=policy)

    oversized_path = tmp_path / "oversized.json"
    oversized_path.write_text(oversized_json, encoding="utf-8")

    def _forbid_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        msg = "Path.open must not be invoked when stat().st_size exceeds max_config_bytes"
        raise AssertionError(msg)

    monkeypatch.setattr(Path, "open", _forbid_open)
    with pytest.raises(ValueError, match="max_config_bytes"):
        load_mcp_servers_config(oversized_path, policy=policy)

    too_many = {
        "mcpServers": {
            "s1": {"url": "https://api.example.com/1"},
            "s2": {"url": "https://api.example.com/2"},
            "s3": {"url": "https://api.example.com/3"},
        }
    }
    with pytest.raises(ValueError, match="max_servers"):
        load_mcp_servers_config(too_many, policy=policy)


@pytest.mark.parametrize(
    "bad_source",
    [
        "{not-valid-json",
        "[]",
        {},
        {"mcpServers": []},
        {"mcpServers": {"bad name": {"url": "https://api.example.com/mcp"}}},
        {"mcpServers": {"_bad": {"url": "https://api.example.com/mcp"}}},
        {"mcpServers": {"api": "not-a-mapping"}},
        {"mcpServers": {"api": {}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "command": "uvx"}}},
        {"mcpServers": {"api": {"type": "sse", "transport": "stdio", "url": "https://api.example.com/sse"}}},
        {"mcpServers": {"api": {"type": "websocket", "url": "https://api.example.com/ws"}}},
        {"mcpServers": {"api": {"type": "stdio", "url": "https://api.example.com/mcp"}}},
        {"mcpServers": {"api": {"type": "sse", "command": "uvx"}}},
        {"mcpServers": {"local": {"command": "uvx", "args": "--bare-string"}}},
        {"mcpServers": {"local": {"command": "uvx", "args": [123]}}},
        {"mcpServers": {"local": {"command": "uvx", "args": ["ok\x00bad"]}}},
        {"mcpServers": {"local": {"command": "uvx", "env": {"BAD=KEY": "1"}}}},
        {"mcpServers": {"local": {"command": "uvx", "env": {"KEY": "bad\x00val"}}}},
        {"mcpServers": {"local": {"command": "uvx", "cwd": "/workspace/\x00bad"}}},
        {"mcpServers": {"local": {"command": "uvx", "headers": {"X-Test": "1"}}}},
        {"mcpServers": {"local": {"command": "uvx", "oauth_enabled": True}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "args": ["--flag"]}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "cwd": "/workspace"}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "env": {"K": "V"}}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "headers": {"X-Bad\r\n": "v"}}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "headers": {"X-Test": "v\r\nInject: 1"}}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "headers": {"X-Test": "v\x00"}}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "protocol_version": "1999-01-01"}}},
        {
            "mcpServers": {
                "api": {
                    "url": "https://api.example.com/mcp",
                    "protocol_version": "2026-07-28",
                    "protocolVersion": "2025-11-25",
                }
            }
        },
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "oauth_enabled": "yes"}}},
        {"mcpServers": {"api": {"url": "https://api.example.com/mcp", "oauth_scopes": "mcp:read"}}},
        {
            "mcpServers": {
                "api": {
                    "url": "https://api.example.com/mcp",
                    "oauth": {"enabled": True},
                    "oauth_enabled": False,
                }
            }
        },
    ],
)
def test_load_mcp_servers_config_rejects_malformed_and_conflicting_entries(bad_source: Any) -> None:
    """`load_mcp_servers_config` rejects malformed schemas, conflicts, bare `args`, and header/env injection."""
    with pytest.raises(ValueError):
        load_mcp_servers_config(bad_source, policy=_permissive_policy())


def test_load_mcp_servers_config_loads_dict_str_bytes_and_path(tmp_path: Path) -> None:
    """`load_mcp_servers_config` accepts dict, JSON str, UTF-8 bytes, and `Path` with full inference."""
    raw_config: dict[str, Any] = {
        "mcpServers": {
            "docs_api": {
                "url": "https://api.example.com/mcp",
                "headers": {"X-Tenant": "acme"},
                "oauth": {"enabled": True, "scopes": ["mcp:read", "mcp:write"]},
            },
            "legacy_feed": {
                "type": "sse",
                "url": "https://legacy.example.com/sse",
                "headers": {"X-Mode": "legacy"},
            },
            "local_tool": {
                "command": sys.executable,
                "args": ["-u", "worker.py"],
                "env": {"APP_ENV": "test"},
                "cwd": str(tmp_path),
            },
        }
    }
    json_bytes = encode_json(raw_config)
    json_str = json_bytes.decode("utf-8")
    config_file = tmp_path / "mcp-servers.json"
    config_file.write_bytes(json_bytes)

    policy = _permissive_policy()
    from_dict = load_mcp_servers_config(raw_config, policy=policy)
    from_str = load_mcp_servers_config(json_str, policy=policy)
    from_bytes = load_mcp_servers_config(json_bytes, policy=policy)
    from_path = load_mcp_servers_config(config_file, policy=policy)

    assert from_dict == from_str == from_bytes == from_path
    assert set(from_dict.servers.keys()) == {"docs_api", "legacy_feed", "local_tool"}

    docs_cfg = from_dict.servers["docs_api"]
    assert docs_cfg.transport == "streamable_http"
    assert docs_cfg.url == "https://api.example.com/mcp"
    assert docs_cfg.headers == {"X-Tenant": "acme"}
    assert docs_cfg.oauth_enabled is True
    assert docs_cfg.oauth_scopes == ("mcp:read", "mcp:write")
    assert docs_cfg.protocol_version is None

    legacy_cfg = from_dict.servers["legacy_feed"]
    assert legacy_cfg.transport == "sse"
    assert legacy_cfg.url == "https://legacy.example.com/sse"

    local_cfg = from_dict.servers["local_tool"]
    assert local_cfg.transport == "stdio"
    assert local_cfg.command == sys.executable
    assert local_cfg.args == ("-u", "worker.py")
    assert local_cfg.env == {"APP_ENV": "test"}
    assert local_cfg.cwd == str(tmp_path)

    round_tripped = decode_json(encode_json(from_dict), target_type=MCPServersConfig)
    assert round_tripped == from_dict


def test_build_transports_and_load_client_group_with_oauth_factory_and_protocol_defaults(tmp_path: Path) -> None:
    """`load_client_group` builds all three transport types, applies protocol defaults, and wires OAuth."""
    raw_config = {
        "mcpServers": {
            "modern_http": {
                "url": "https://api.example.com/mcp",
                "headers": {"X-Api-Key": "test-token-placeholder"},
                "oauth_enabled": True,
                "oauth_scopes": ["mcp:tools"],
            },
            "pinned_http": {
                "type": "streamable-http",
                "url": "https://api.example.com/v2/mcp",
                "protocol_version": "2025-11-25",
            },
            "legacy_sse": {
                "transport": "sse",
                "url": "https://legacy.example.com/sse",
                "oauth_enabled": True,
                "oauth_scopes": ["mcp:events"],
            },
            "local_stdio": {
                "command": sys.executable,
                "args": ["-c", "print('ok')"],
                "cwd": str(tmp_path),
            },
        }
    }
    policy = _permissive_policy()

    with pytest.raises(ValueError, match="requires an explicit oauth_factory"):
        load_client_group(raw_config, policy=policy)

    created_providers: dict[str, OAuthClientProvider] = {}

    def _oauth_factory(server: MCPClientServerConfig) -> OAuthClientProvider:
        provider = OAuthClientProvider(
            OAuthClientConfig(
                client_id=f"client-{server.name}",
                scopes=server.oauth_scopes,
                url_policy=policy.url_policy,
            )
        )
        created_providers[server.name] = provider
        return provider

    group = load_client_group(
        raw_config,
        policy=policy,
        oauth_factory=_oauth_factory,
        separator="::",
        strict_collisions=False,
    )
    assert isinstance(group, ClientGroup)
    assert isinstance(group, MCPClientTransport)

    built = group.clients
    modern = built["modern_http"]
    pinned = built["pinned_http"]
    legacy = built["legacy_sse"]
    stdio = built["local_stdio"]

    assert isinstance(modern, StreamableHTTPTransport)
    assert modern.protocol_version == "2026-07-28"
    assert modern._url_policy == policy.url_policy
    assert modern._effective_auth is created_providers["modern_http"]
    assert created_providers["modern_http"].config.scopes == ("mcp:tools",)

    assert isinstance(pinned, StreamableHTTPTransport)
    assert pinned.protocol_version == "2025-11-25"
    assert pinned._effective_auth is None

    assert isinstance(legacy, LegacySSEClientTransport)
    assert legacy.protocol_version == "2025-03-26"
    assert legacy._url_policy == policy.url_policy
    assert legacy._effective_auth is created_providers["legacy_sse"]
    assert created_providers["legacy_sse"].config.scopes == ("mcp:events",)

    assert isinstance(stdio, StdioClientTransport)
    assert stdio.protocol_version == "2025-11-25"
    assert stdio.policy == policy.stdio_policy
    assert stdio.command == sys.executable
    assert stdio.args == ("-c", "print('ok')")


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"allow_http": "yes"}, TypeError),
        ({"allow_sse": 1}, TypeError),
        ({"allow_stdio": 0}, TypeError),
        ({"url_policy": object()}, TypeError),
        ({"stdio_policy": object()}, TypeError),
        ({"max_servers": 0}, ValueError),
        ({"max_servers": True}, ValueError),
        ({"max_config_bytes": -1}, ValueError),
        ({"max_config_bytes": False}, ValueError),
    ],
)
def test_mcp_client_config_policy_validation(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """`MCPClientConfigPolicy` rejects invalid flag types, sub-policy types, and non-positive caps."""
    with pytest.raises(exc_type):
        MCPClientConfigPolicy(**kwargs)


def test_build_transports_from_config_validates_direct_config_and_factory_types() -> None:
    """`build_transports_from_config` enforces fail-closed policy and rejects invalid `oauth_factory` returns."""
    direct_config = MCPServersConfig(
        servers={
            "api": MCPClientServerConfig(
                name="api",
                transport="streamable_http",
                url="https://api.example.com/mcp",
                oauth_enabled=True,
            )
        }
    )
    with pytest.raises(ValueError, match="disallowed by policy"):
        build_transports_from_config(direct_config)

    def _bad_factory(_cfg: MCPClientServerConfig) -> Any:
        return object()

    policy = _permissive_policy()
    with pytest.raises(TypeError, match="must return an OAuthClientProvider"):
        build_transports_from_config(direct_config, policy=policy, oauth_factory=_bad_factory)

    bad_source: Any = 12345
    with pytest.raises(TypeError, match="source must be"):
        load_mcp_servers_config(bad_source, policy=policy)

    bad_policy: Any = object()
    with pytest.raises(TypeError, match="MCPClientConfigPolicy"):
        load_mcp_servers_config({"mcpServers": {}}, policy=bad_policy)

    bad_config: Any = {"servers": {}}
    with pytest.raises(TypeError, match="MCPServersConfig"):
        build_transports_from_config(bad_config, policy=policy)

    bad_factory_obj: Any = "not-callable"
    with pytest.raises(TypeError, match="oauth_factory must be callable"):
        build_transports_from_config(direct_config, policy=policy, oauth_factory=bad_factory_obj)

    tight_policy = MCPClientConfigPolicy(
        allow_http=True,
        url_policy=policy.url_policy,
        max_servers=1,
    )
    two_servers = MCPServersConfig(
        servers={
            "s1": MCPClientServerConfig(name="s1", transport="streamable_http", url="https://api.example.com/1"),
            "s2": MCPClientServerConfig(name="s2", transport="streamable_http", url="https://api.example.com/2"),
        }
    )
    with pytest.raises(ValueError, match="max_servers"):
        build_transports_from_config(two_servers, policy=tight_policy)

    bool_oauth = load_mcp_servers_config(
        {
            "mcpServers": {
                "enabled_api": {"url": "https://api.example.com/1", "oauth": True},
                "disabled_api": {"url": "https://api.example.com/2", "oauth": False},
            }
        },
        policy=policy,
    )
    assert bool_oauth.servers["enabled_api"].oauth_enabled is True
    assert bool_oauth.servers["disabled_api"].oauth_enabled is False


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"name": "a", "transport": "invalid", "url": "https://api.example.com/mcp"}, ValueError),
        (
            {"name": "a", "transport": "streamable_http", "url": "https://api.example.com/mcp", "oauth_enabled": "yes"},
            TypeError,
        ),
        ({"name": "a", "transport": "stdio", "command": ""}, ValueError),
        ({"name": "a", "transport": "stdio", "command": "uvx", "url": "https://api.example.com/mcp"}, ValueError),
        ({"name": "a", "transport": "stdio", "command": "uvx", "headers": {"X-A": "1"}}, ValueError),
        ({"name": "a", "transport": "stdio", "command": "uvx", "oauth_enabled": True}, ValueError),
        ({"name": "a", "transport": "streamable_http", "url": ""}, ValueError),
        (
            {"name": "a", "transport": "streamable_http", "url": "https://api.example.com/mcp", "command": "uvx"},
            ValueError,
        ),
        ({"name": "a", "transport": "sse", "url": "https://legacy.example.com/sse", "args": ("--x",)}, ValueError),
    ],
)
def test_mcp_client_server_config_direct_validation(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """`MCPClientServerConfig` validates required and conflicting fields on direct construction."""
    with pytest.raises(exc_type):
        MCPClientServerConfig(**kwargs)


def test_mcp_servers_config_rejects_mismatched_key_or_invalid_entry() -> None:
    """`MCPServersConfig` rejects non-mapping `servers`, non-config values, and key/name mismatches."""
    cfg = MCPClientServerConfig(name="alpha", transport="streamable_http", url="https://api.example.com/mcp")
    with pytest.raises(ValueError, match="does not match config name"):
        MCPServersConfig(servers={"beta": cfg})

    bad_entry: Any = {"alpha": "not-a-config"}
    with pytest.raises(TypeError, match="MCPClientServerConfig"):
        MCPServersConfig(servers=bad_entry)

    bad_map: Any = [cfg]
    with pytest.raises(TypeError, match="servers must be a mapping"):
        MCPServersConfig(servers=bad_map)


@pytest.mark.parametrize("filename", ["group.py", "config_loader.py"])
def test_transports_group_and_config_loader_have_zero_acp_imports(filename: str) -> None:
    """`group.py` and `config_loader.py` remain completely isolated from `litestar_mcp.acp`."""
    repo_root = Path(__file__).resolve().parents[2]
    module_path = repo_root / "litestar_mcp" / "mcp" / "transports" / filename
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules.append(node.module)

    assert all("litestar_mcp.acp" not in mod and not mod.startswith("acp") for mod in imported_modules)
    assert MCPClientServerConfig.__module__ == "litestar_mcp.mcp.transports.config_loader"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fanout_method",
    [
        "initialize",
        "notify",
        "list_tools",
        "list_resources",
        "list_resource_templates",
        "list_prompts",
    ],
)
async def test_client_group_cancels_and_drains_siblings_on_first_failure(fanout_method: str) -> None:
    """`_gather_children` cancels and drains sibling tasks before re-raising the first child exception."""
    sibling_started = asyncio.Event()
    sibling_cleaned_up = False

    class _FanoutTransport(_FakeTransport):
        def __init__(self, *, fail_fast: bool) -> None:
            super().__init__(label="fail" if fail_fast else "slow")
            self._fail_fast = fail_fast

        async def _act(self) -> None:
            nonlocal sibling_cleaned_up
            if self._fail_fast:
                await sibling_started.wait()
                msg = f"{fanout_method} failed"
                raise MCPClientError(msg)
            sibling_started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                sibling_cleaned_up = True
                raise

        async def initialize(self, *, capabilities: Mapping[str, Any] | None = None) -> dict[str, Any]:
            await self._act()
            return {}

        async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
            await self._act()

        async def list_tools(self) -> list[dict[str, Any]]:
            await self._act()
            return []

        async def list_resources(self) -> list[dict[str, Any]]:
            await self._act()
            return []

        async def list_resource_templates(self) -> list[dict[str, Any]]:
            await self._act()
            return []

        async def list_prompts(self) -> list[dict[str, Any]]:
            await self._act()
            return []

    group = ClientGroup(
        {"fast_fail": _FanoutTransport(fail_fast=True), "slow_sibling": _FanoutTransport(fail_fast=False)}
    )
    with pytest.raises(MCPClientError, match=f"{fanout_method} failed"):
        if fanout_method == "initialize":
            await group.initialize()
        elif fanout_method == "notify":
            await group.notify("notifications/test")
        elif fanout_method == "list_tools":
            await group.list_tools()
        elif fanout_method == "list_resources":
            await group.list_resources()
        elif fanout_method == "list_resource_templates":
            await group.list_resource_templates()
        else:
            await group.list_prompts()

    assert sibling_cleaned_up is True


@pytest.mark.asyncio
async def test_load_client_group_closes_oauth_factory_providers_on_close() -> None:
    """`ClientGroup.close()` closes `OAuthClientProvider` instances created by `oauth_factory`."""
    policy = _permissive_policy()
    raw_config = {
        "mcpServers": {
            "api": {"url": "https://api.example.com/mcp", "oauth_enabled": True},
            "sse_api": {"type": "sse", "url": "https://legacy.example.com/sse", "oauth_enabled": True},
        }
    }
    created_providers: list[OAuthClientProvider] = []
    opened_clients: list[Any] = []

    def _oauth_factory(server: MCPClientServerConfig) -> OAuthClientProvider:
        provider = OAuthClientProvider(
            OAuthClientConfig(client_id=f"c-{server.name}", url_policy=policy.url_policy),
        )
        opened_clients.append(provider._get_http_client())
        created_providers.append(provider)
        return provider

    group = load_client_group(raw_config, policy=policy, oauth_factory=_oauth_factory)
    assert len(created_providers) == 2
    assert all(client.is_closed is False for client in opened_clients)

    await group.close()
    assert all(client.is_closed is True for client in opened_clients)
    assert all(provider._owned_http_client is None for provider in created_providers)


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"url": "https://api.example.com/mcp", "oauth_scopes": ["mcp:read"]},
        {"url": "https://api.example.com/mcp", "oauth_enabled": False, "oauth_scopes": ["mcp:read"]},
        {"url": "https://api.example.com/mcp", "oauth": {"enabled": False, "scopes": ["mcp:read"]}},
        {"url": "https://api.example.com/mcp", "oauth": {"enabled": None}},
    ],
)
def test_config_rejects_oauth_scopes_when_oauth_disabled_and_none_nested_enabled(bad_entry: dict[str, Any]) -> None:
    """Config loader rejects non-empty `oauth_scopes` when OAuth is disabled and `oauth.enabled=None`."""
    with pytest.raises(ValueError):
        load_mcp_servers_config({"mcpServers": {"api": bad_entry}}, policy=_permissive_policy())


def test_server_config_direct_rejects_oauth_scopes_when_oauth_disabled() -> None:
    """`MCPClientServerConfig` rejects non-empty `oauth_scopes` when `oauth_enabled=False`."""
    with pytest.raises(ValueError, match="oauth_scopes"):
        MCPClientServerConfig(
            name="api",
            transport="streamable_http",
            url="https://api.example.com/mcp",
            oauth_enabled=False,
            oauth_scopes=("mcp:read",),
        )

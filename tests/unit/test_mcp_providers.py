"""Unit tests for outbound SSRF URL policy and layered MCP providers."""

import ast
import contextlib
import copy
import importlib
import ipaddress
import json
import socket
import sys
import types
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import pytest
from litestar import Litestar, get

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCErrorException
from litestar_mcp.mcp._network import (
    OutboundURLPolicy,
    URLPolicyError,
    resolve_and_validate_url,
    validate_outbound_url,
)
from litestar_mcp.mcp.app import MCP
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.mcp.providers import (
    VERSION_META_KEY,
    LocalProvider,
    MountedServerProvider,
    PromptDescriptor,
    Provider,
    ProxyProvider,
    RemoteMCPClient,
    ResourceDescriptor,
    ResourceTemplateDescriptor,
    ScopedProvider,
    ToolDescriptor,
)
from litestar_mcp.mcp.service import MCPRequestContext

_UNSPECIFIED_IPV4 = str(ipaddress.IPv4Address(0))


class _FakeRemoteClient:
    """In-memory fake `RemoteMCPClient` recording calls and returning scripted responses."""

    def __init__(
        self,
        handler: Callable[[str, dict[str, Any]], dict[str, Any]],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        recorded = copy.deepcopy(params) if params is not None else {}
        self.calls.append((method, recorded))
        return self._handler(method, recorded)


class _SimpleProvider:
    """Minimal `Provider` implementation accepting only `version` (no `exact_version`)."""

    def __init__(self, name: str = "simple") -> None:
        self._name = name
        self.closed = False
        self.tool_calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.resource_reads: list[tuple[str, str | None]] = []
        self.prompt_gets: list[tuple[str, dict[str, str], str | None]] = []

    @property
    def name(self) -> str:
        return self._name

    async def list_tools(self, context: MCPRequestContext | None = None) -> Sequence[ToolDescriptor]:
        return [ToolDescriptor(name="ping", description="Ping", source_provider=self._name)]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        self.tool_calls.append((name, dict(arguments), version))
        return {"content": [{"type": "text", "text": f"pong:{name}:{version}"}], "isError": False}

    async def list_resources(self, context: MCPRequestContext | None = None) -> Sequence[ResourceDescriptor]:
        return [ResourceDescriptor(uri="simple://item", name="item", source_provider=self._name)]

    async def list_resource_templates(
        self, context: MCPRequestContext | None = None
    ) -> Sequence[ResourceTemplateDescriptor]:
        return [
            ResourceTemplateDescriptor(
                uri_template="simple://items/{item_id}",
                name="item_tpl",
                source_provider=self._name,
            )
        ]

    async def read_resource(
        self,
        uri: str,
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        self.resource_reads.append((uri, version))
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"read:{uri}:{version}"}]}

    async def list_prompts(self, context: MCPRequestContext | None = None) -> Sequence[PromptDescriptor]:
        return [PromptDescriptor(name="greet", description="Greet", source_provider=self._name)]

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, str],
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        self.prompt_gets.append((name, dict(arguments), version))
        return {"messages": [{"role": "user", "content": {"type": "text", "text": f"{name}:{version}"}}]}

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("url", "policy"),
    [
        ("", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("   ", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        (" https://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/mcp\n", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/\x00mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/\x7fmcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/mcp", None),
        ("https://api.example.com/mcp", OutboundURLPolicy()),
        ("https://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("  ",))),
        ("http://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://other.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com:8443/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com:443",))),
        ("https://user:pass@api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://user@api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://@api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/mcp#frag", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com/mcp#", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com./mcp", OutboundURLPolicy(allowed_hosts=("api.example.com.", "api.example.com"))),
        ("https://.api.example.com/mcp", OutboundURLPolicy(require_host_allowlist=False)),
        ("https://api..example.com/mcp", OutboundURLPolicy(require_host_allowlist=False)),
        ("file:///etc/passwd", OutboundURLPolicy(require_host_allowlist=False)),
        ("ftp://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("ws://api.example.com/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("/relative/path", OutboundURLPolicy(require_host_allowlist=False)),
        ("https://localhost/mcp", OutboundURLPolicy(allowed_hosts=("localhost",))),
        ("https://sub.localhost/mcp", OutboundURLPolicy(allowed_hosts=("sub.localhost",))),
        (
            "https://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/mcp",
            OutboundURLPolicy(require_host_allowlist=False),
        ),
        ("https://100.64.0.1/mcp", OutboundURLPolicy(allowed_hosts=("100.64.0.1",))),
        ("https://127.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("127.0.0.1",))),
        ("https://127.1/mcp", OutboundURLPolicy(require_host_allowlist=False)),
        ("https://10.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("10.0.0.1",))),
        ("https://172.16.0.1/mcp", OutboundURLPolicy(allowed_hosts=("172.16.0.1",))),
        ("https://192.168.1.10/mcp", OutboundURLPolicy(allowed_hosts=("192.168.1.10",))),
        ("https://169.254.169.254/latest/meta-data/", OutboundURLPolicy(allowed_hosts=("169.254.169.254",))),
        (f"https://{_UNSPECIFIED_IPV4}/mcp", OutboundURLPolicy(allowed_hosts=(_UNSPECIFIED_IPV4,))),
        ("https://224.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("224.0.0.1",))),
        ("https://240.0.0.1/mcp", OutboundURLPolicy(allowed_hosts=("240.0.0.1",))),
        ("https://[::1]/mcp", OutboundURLPolicy(allowed_hosts=("[::1]",))),
        ("https://[::]/mcp", OutboundURLPolicy(allowed_hosts=("[::]",))),
        ("https://[fe80::1]/mcp", OutboundURLPolicy(allowed_hosts=("[fe80::1]",))),
        ("https://[fe80::1%25eth0]/mcp", OutboundURLPolicy(require_host_allowlist=False)),
        ("https://[fe80::1%eth0]/mcp", OutboundURLPolicy(require_host_allowlist=False)),
        ("https://[::ffff:169.254.169.254]/mcp", OutboundURLPolicy(allowed_hosts=("[::ffff:169.254.169.254]",))),
        ("https://[::ffff:127.0.0.1]/mcp", OutboundURLPolicy(allowed_hosts=("[::ffff:127.0.0.1]",))),
        ("https://[64:ff9b::169.254.169.254]/mcp", OutboundURLPolicy(allowed_hosts=("[64:ff9b::169.254.169.254]",))),
        ("https://[64:ff9b:1::1]/mcp", OutboundURLPolicy(allowed_hosts=("[64:ff9b:1::1]",))),
        ("https://api.example.com:0/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
        ("https://api.example.com:99999/mcp", OutboundURLPolicy(allowed_hosts=("api.example.com",))),
    ],
)
def test_validate_outbound_url_rejects_disallowed_targets(
    url: str,
    policy: OutboundURLPolicy | None,
) -> None:
    """`validate_outbound_url` fails closed on invalid syntax, scheme, allowlist, and SSRF targets."""
    with pytest.raises(URLPolicyError):
        validate_outbound_url(url, policy=policy)


@pytest.mark.parametrize(
    ("url", "policy"),
    [
        (
            "https://api.example.com/mcp",
            OutboundURLPolicy(allowed_hosts=("api.example.com",)),
        ),
        (
            "HTTPS://API.Example.COM:443/mcp?foo=bar",
            OutboundURLPolicy(allowed_hosts=("api.example.com:443",)),
        ),
        (
            "https://api.example.com:8443/mcp",
            OutboundURLPolicy(allowed_hosts=("api.example.com:8443",)),
        ),
        (
            "http://api.example.com/mcp",
            OutboundURLPolicy(allowed_hosts=("api.example.com",), allow_insecure_http=True),
        ),
        (
            "https://93.184.216.34/mcp",
            OutboundURLPolicy(allowed_hosts=("93.184.216.34",)),
        ),
        (
            "https://[2606:2800:220:1:248:1893:25c8:1946]/mcp",
            OutboundURLPolicy(allowed_hosts=("[2606:2800:220:1:248:1893:25c8:1946]:443",)),
        ),
        (
            "http://127.0.0.1:8000/mcp",
            OutboundURLPolicy(
                allowed_hosts=("127.0.0.1:8000",),
                allow_insecure_http=True,
                allow_private_networks=True,
            ),
        ),
        (
            "https://api.example.com/mcp",
            OutboundURLPolicy(require_host_allowlist=False),
        ),
    ],
)
def test_validate_outbound_url_accepts_permitted_targets(
    url: str,
    policy: OutboundURLPolicy,
) -> None:
    """`validate_outbound_url` returns valid allowlisted URLs unchanged."""
    assert validate_outbound_url(url, policy=policy) == url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_ips",
    [
        ("10.0.0.1",),
        ("100.64.0.1",),
        ("64:ff9b::169.254.169.254",),
        ("::ffff:127.0.0.1",),
        ("::ffff:169.254.169.254",),
        ("169.254.169.254",),
        ("93.184.216.34", "10.0.0.1"),
        ("fe80::1%eth0",),
    ],
)
async def test_resolve_and_validate_url_rejects_private_dns_results(
    monkeypatch: pytest.MonkeyPatch,
    resolved_ips: tuple[str, ...],
) -> None:
    """`resolve_and_validate_url` blocks DNS responses containing any non-global address."""

    def fake_getaddrinfo(
        host: str,
        port: int,
        family: int = 0,
        socktype: int = 0,
    ) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
        entries: list[tuple[int, int, int, str, tuple[Any, ...]]] = []
        for ip in resolved_ips:
            af = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr: tuple[Any, ...] = (ip, port, 0, 0) if af == socket.AF_INET6 else (ip, port)
            entries.append((af, socket.SOCK_STREAM, 0, "", sockaddr))
        return entries

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    policy = OutboundURLPolicy(allowed_hosts=("api.example.com",))

    with pytest.raises(URLPolicyError):
        await resolve_and_validate_url("https://api.example.com/mcp", policy=policy)


@pytest.mark.asyncio
async def test_resolve_and_validate_url_accepts_global_dns_and_handles_dns_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`resolve_and_validate_url` accepts global DNS answers and raises `URLPolicyError` on DNS failure."""
    recorded: list[tuple[str, int, int, int]] = []

    def fake_global(
        host: str,
        port: int,
        family: int = 0,
        socktype: int = 0,
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        recorded.append((host, port, family, socktype))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_global)
    policy = OutboundURLPolicy(allowed_hosts=("api.example.com",))
    result = await resolve_and_validate_url("https://api.example.com/mcp", policy=policy)
    assert result == "https://api.example.com/mcp"
    assert recorded == [("api.example.com", 443, 0, socket.SOCK_STREAM)]

    def fake_fail(*_args: Any, **_kwargs: Any) -> list[Any]:
        err_msg = "name resolution failed"
        raise socket.gaierror(err_msg)

    monkeypatch.setattr(socket, "getaddrinfo", fake_fail)
    with pytest.raises(URLPolicyError, match="Failed to resolve"):
        await resolve_and_validate_url("https://api.example.com/mcp", policy=policy)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [])
    with pytest.raises(URLPolicyError, match="did not resolve"):
        await resolve_and_validate_url("https://api.example.com/mcp", policy=policy)

    private_policy = OutboundURLPolicy(allowed_hosts=("api.example.com",), allow_private_networks=True)
    assert await resolve_and_validate_url("https://api.example.com/mcp", policy=private_policy) == (
        "https://api.example.com/mcp"
    )


def test_tool_descriptor_to_mcp_dict_round_trip_and_isolation() -> None:
    """`ToolDescriptor.to_mcp_dict` injects `VERSION_META_KEY`, omits `None` fields, and deep-copies nested data."""
    minimal = ToolDescriptor(name="echo")
    assert minimal.to_mcp_dict() == {
        "name": "echo",
        "description": "",
        "inputSchema": {"type": "object", "properties": {}},
    }

    caller_schema: dict[str, Any] = {"type": "object", "properties": {"q": {"type": "string"}}}
    caller_output: dict[str, Any] = {"type": "object", "properties": {"hits": {"type": "integer"}}}
    caller_annotations: dict[str, Any] = {"readOnlyHint": True}
    caller_icons: list[dict[str, Any]] = [{"src": "https://example.com/icon.svg"}]
    caller_meta: dict[str, Any] = {"nested": {"flag": True}}

    full = ToolDescriptor(
        name="search",
        description="Search catalog",
        input_schema=caller_schema,
        output_schema=caller_output,
        annotations=caller_annotations,
        title="Search",
        icons=caller_icons,
        meta=caller_meta,
        version="2.1.0",
        tags=("public",),
        source_provider="catalog",
        original_name="raw_search",
    )
    rendered = full.to_mcp_dict()
    assert rendered == {
        "name": "search",
        "description": "Search catalog",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "outputSchema": {"type": "object", "properties": {"hits": {"type": "integer"}}},
        "annotations": {"readOnlyHint": True},
        "title": "Search",
        "icons": [{"src": "https://example.com/icon.svg"}],
        "_meta": {"nested": {"flag": True}, VERSION_META_KEY: "2.1.0"},
    }
    assert VERSION_META_KEY not in caller_meta

    rendered["inputSchema"]["properties"]["q"]["type"] = "number"
    rendered["outputSchema"]["properties"]["hits"]["type"] = "string"
    rendered["annotations"]["readOnlyHint"] = False
    rendered["icons"][0]["src"] = "mutated"
    rendered["_meta"]["nested"]["flag"] = False

    assert full.input_schema["properties"]["q"]["type"] == "string"
    assert full.output_schema is not None
    assert full.output_schema["properties"]["hits"]["type"] == "integer"
    assert full.annotations is not None
    assert full.annotations["readOnlyHint"] is True
    assert full.icons is not None
    assert full.icons[0]["src"] == "https://example.com/icon.svg"
    assert full.meta is not None
    assert full.meta["nested"]["flag"] is True


def test_resource_template_and_prompt_descriptors_to_mcp_dict() -> None:
    """Resource, template, and prompt descriptors omit `None` fields, inject version meta, and deep-copy."""
    res_meta: dict[str, Any] = {"owner": "core"}
    resource = ResourceDescriptor(
        uri="app://status",
        name="status",
        description="Service status",
        mime_type="text/plain",
        title="Status",
        icons=[{"src": "https://example.com/s.png"}],
        meta=res_meta,
        version="1.0.0",
    )
    res_dict = resource.to_mcp_dict()
    assert res_dict == {
        "uri": "app://status",
        "name": "status",
        "description": "Service status",
        "mimeType": "text/plain",
        "title": "Status",
        "icons": [{"src": "https://example.com/s.png"}],
        "_meta": {"owner": "core", VERSION_META_KEY: "1.0.0"},
    }
    assert VERSION_META_KEY not in res_meta
    res_dict["_meta"]["owner"] = "mutated"
    assert resource.meta == {"owner": "core"}

    minimal_resource = ResourceDescriptor(uri="app://min", name="min")
    assert minimal_resource.to_mcp_dict() == {
        "uri": "app://min",
        "name": "min",
        "description": "",
        "mimeType": "application/json",
    }

    template = ResourceTemplateDescriptor(
        uri_template="app://items/{item_id}",
        name="item",
        version="1.2.0",
    )
    assert template.to_mcp_dict() == {
        "uriTemplate": "app://items/{item_id}",
        "name": "item",
        "description": "",
        "mimeType": "application/json",
        "_meta": {VERSION_META_KEY: "1.2.0"},
    }

    prompt_args = [{"name": "topic", "required": True}]
    prompt = PromptDescriptor(
        name="summarize",
        title="Summarize",
        description="Summarize text",
        arguments=prompt_args,
        version="3.0.0",
    )
    prompt_dict = prompt.to_mcp_dict()
    assert prompt_dict == {
        "name": "summarize",
        "title": "Summarize",
        "description": "Summarize text",
        "arguments": [{"name": "topic", "required": True}],
        "_meta": {VERSION_META_KEY: "3.0.0"},
    }
    prompt_dict["arguments"][0]["name"] = "changed"
    assert prompt.arguments == [{"name": "topic", "required": True}]

    minimal_prompt = PromptDescriptor(name="plain")
    assert minimal_prompt.to_mcp_dict() == {"name": "plain"}


@pytest.mark.asyncio
async def test_local_provider_delegates_callbacks_and_exact_version() -> None:
    """`LocalProvider` delegates listing and forwards `(version, exact_version)` on invocations."""
    recorded_tool_calls: list[tuple[str, dict[str, Any], MCPRequestContext | None, str | None, bool]] = []
    recorded_resource_reads: list[tuple[str, MCPRequestContext | None, str | None, bool]] = []
    recorded_prompt_gets: list[tuple[str, dict[str, str], MCPRequestContext | None, str | None, bool]] = []

    tool_desc = ToolDescriptor(name="search", version="1.0.0", source_provider="local")
    res_desc = ResourceDescriptor(uri="local://doc", name="doc", source_provider="local")
    tpl_desc = ResourceTemplateDescriptor(uri_template="local://doc/{doc_id}", name="doc_tpl")
    prompt_desc = PromptDescriptor(name="ask", version="2.0.0")

    async def list_tools(ctx: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        return [tool_desc]

    async def call_tool(
        name: str,
        arguments: dict[str, Any],
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_tool_calls.append((name, arguments, ctx, version, exact_version))
        return {"content": [{"type": "text", "text": f"{name}@{version}:{exact_version}"}], "isError": False}

    async def list_resources(ctx: MCPRequestContext | None) -> Sequence[ResourceDescriptor]:
        return [res_desc]

    async def list_templates(ctx: MCPRequestContext | None) -> Sequence[ResourceTemplateDescriptor]:
        return [tpl_desc]

    async def read_resource(
        uri: str,
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_resource_reads.append((uri, ctx, version, exact_version))
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"{version}:{exact_version}"}]}

    async def list_prompts(ctx: MCPRequestContext | None) -> Sequence[PromptDescriptor]:
        return [prompt_desc]

    async def get_prompt(
        name: str,
        arguments: dict[str, str],
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_prompt_gets.append((name, arguments, ctx, version, exact_version))
        return {
            "messages": [{"role": "user", "content": {"type": "text", "text": f"{name}:{version}:{exact_version}"}}]
        }

    provider = LocalProvider(
        name="app_local",
        list_tools=list_tools,
        call_tool=call_tool,
        list_resources=list_resources,
        list_resource_templates=list_templates,
        read_resource=read_resource,
        list_prompts=list_prompts,
        get_prompt=get_prompt,
    )
    assert isinstance(provider, Provider)
    assert provider.name == "app_local"

    ctx = MCPRequestContext(client_id="client-1", owner_id="user:42")
    assert list(await provider.list_tools(ctx)) == [tool_desc]
    assert list(await provider.list_resources(ctx)) == [res_desc]
    assert list(await provider.list_resource_templates(ctx)) == [tpl_desc]
    assert list(await provider.list_prompts(ctx)) == [prompt_desc]

    tool_res = await provider.call_tool("search", {"q": "mcp"}, ctx, version="1.0.0", exact_version=True)
    assert tool_res["content"][0]["text"] == "search@1.0.0:True"
    unversioned_res = await provider.call_tool("search", {}, ctx, version=None, exact_version=True)
    assert unversioned_res["content"][0]["text"] == "search@None:True"
    assert recorded_tool_calls == [
        ("search", {"q": "mcp"}, ctx, "1.0.0", True),
        ("search", {}, ctx, None, True),
    ]

    res_out = await provider.read_resource("local://doc", ctx, version=None, exact_version=True)
    assert res_out["contents"][0]["text"] == "None:True"
    assert recorded_resource_reads == [("local://doc", ctx, None, True)]

    prompt_out = await provider.get_prompt("ask", {"topic": "mcp"}, ctx, version="2.0.0", exact_version=True)
    assert prompt_out["messages"][0]["content"]["text"] == "ask:2.0.0:True"
    assert recorded_prompt_gets == [("ask", {"topic": "mcp"}, ctx, "2.0.0", True)]


@pytest.mark.asyncio
async def test_local_provider_defaults_raise_invalid_params() -> None:
    """`LocalProvider` without callbacks returns empty lists and raises `INVALID_PARAMS` on invocations."""
    empty_provider = LocalProvider()
    assert empty_provider.name == "local"
    assert list(await empty_provider.list_tools()) == []
    assert list(await empty_provider.list_resources()) == []
    assert list(await empty_provider.list_resource_templates()) == []
    assert list(await empty_provider.list_prompts()) == []
    with pytest.raises(JSONRPCErrorException) as tool_exc:
        await empty_provider.call_tool("missing", {})
    assert tool_exc.value.error.code == INVALID_PARAMS
    with pytest.raises(JSONRPCErrorException) as res_exc:
        await empty_provider.read_resource("missing://x")
    assert res_exc.value.error.code == INVALID_PARAMS
    with pytest.raises(JSONRPCErrorException) as prompt_exc:
        await empty_provider.get_prompt("missing", {})
    assert prompt_exc.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_mounted_server_provider_wraps_standalone_mcp_server() -> None:
    """`MountedServerProvider` lists and invokes tools, resources, templates, and prompts on a real `MCP` server."""
    child = MCP("billing")

    @child.tool()
    def create_invoice(amount: int) -> dict[str, int]:
        """Create a billing invoice."""
        return {"amount": amount, "tax": amount // 10}

    @child.resource("billing://summary")
    def billing_summary() -> dict[str, str]:
        """Return billing summary."""
        return {"status": "healthy"}

    @child.resource("billing://invoices/{invoice_id}")
    def get_invoice(invoice_id: str) -> dict[str, str]:
        """Return one invoice by ID."""
        return {"invoice_id": invoice_id}

    @child.prompt()
    def invoice_prompt(customer: str) -> str:
        """Draft a billing prompt."""
        return f"Draft invoice for {customer}"

    provider = MountedServerProvider(child)
    assert isinstance(provider, Provider)
    assert provider.name == "billing"
    assert provider.server is child

    tools = await provider.list_tools()
    assert [tool.name for tool in tools] == ["create_invoice"]
    assert tools[0].source_provider == "billing"

    call_result = await provider.call_tool("create_invoice", {"amount": 200})
    assert call_result["isError"] is False
    assert json.loads(call_result["content"][0]["text"]) == {"amount": 200, "tax": 20}

    resources = await provider.list_resources()
    assert "billing://summary" in {res.uri for res in resources}

    summary = await provider.read_resource("billing://summary")
    assert json.loads(summary["contents"][0]["text"]) == {"status": "healthy"}

    templates = await provider.list_resource_templates()
    assert [tpl.uri_template for tpl in templates] == ["billing://invoices/{invoice_id}"]

    invoice = await provider.read_resource("billing://invoices/inv-99")
    assert json.loads(invoice["contents"][0]["text"]) == {"invoice_id": "inv-99"}

    prompts = await provider.list_prompts()
    assert [prompt.name for prompt in prompts] == ["invoice_prompt"]

    rendered = await provider.get_prompt("invoice_prompt", {"customer": "Acme"})
    assert rendered["messages"][0]["content"]["text"] == "Draft invoice for Acme"


class _ClosableChildProvider:
    def __init__(self, label: str, closed_events: list[str], *, fail: bool = False) -> None:
        self.name = label
        self._closed_events = closed_events
        self._fail = fail

    async def list_tools(self, context: MCPRequestContext | None = None) -> list[ToolDescriptor]:
        return []

    async def list_resources(self, context: MCPRequestContext | None = None) -> list[ResourceDescriptor]:
        return []

    async def list_resource_templates(
        self,
        context: MCPRequestContext | None = None,
    ) -> list[ResourceTemplateDescriptor]:
        return []

    async def list_prompts(self, context: MCPRequestContext | None = None) -> list[PromptDescriptor]:
        return []

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        return {}

    async def read_resource(
        self,
        uri: str,
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        return {}

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, str],
        context: MCPRequestContext | None = None,
        *,
        version: str | None = None,
    ) -> dict[str, Any]:
        return {}

    async def close(self) -> None:
        self._closed_events.append(self.name)
        if self._fail:
            msg = "close boom"
            raise RuntimeError(msg)


@pytest.mark.asyncio
async def test_mounted_server_provider_collectors_version_meta_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MountedServerProvider` uses `collect_*_descriptors`, injects frozen version meta, and closes child providers."""
    captured_calls: list[tuple[str, dict[str, Any], MCPRequestContext]] = []

    class _FakeChildService:
        async def collect_tool_descriptors(self, ctx: MCPRequestContext) -> list[ToolDescriptor]:
            return [
                ToolDescriptor(name="t1", tags=("alpha",), version="1.0.0"),
                ToolDescriptor(name="t2", tags=("beta",), version="2.0.0"),
            ]

        async def collect_resource_descriptors(self, ctx: MCPRequestContext) -> list[ResourceDescriptor]:
            return [ResourceDescriptor(uri="child://r1", name="r1", tags=("docs",), version="1.1.0")]

        async def collect_template_descriptors(self, ctx: MCPRequestContext) -> list[ResourceTemplateDescriptor]:
            return [ResourceTemplateDescriptor(uri_template="child://r/{item_id}", name="r_tpl", tags=("docs",))]

        async def collect_prompt_descriptors(self, ctx: MCPRequestContext) -> list[PromptDescriptor]:
            return [PromptDescriptor(name="p1", tags=("ops",), version="3.0.0")]

        async def tools_call(self, params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
            captured_calls.append(("tools/call", params, ctx))
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

        async def resources_read(self, params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
            captured_calls.append(("resources/read", params, ctx))
            return {"contents": [{"uri": params["uri"], "mimeType": "text/plain", "text": "ok"}]}

        async def prompts_get(self, params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
            captured_calls.append(("prompts/get", params, ctx))
            return {"messages": [{"role": "user", "content": {"type": "text", "text": "ok"}}]}

    child = MCP("nested")
    closed_events: list[str] = []

    child.plugin.registry.add_provider(_ClosableChildProvider("first", closed_events, fail=True))
    child.plugin.registry.add_provider(_ClosableChildProvider("second", closed_events))

    provider = MountedServerProvider(child, name="mounted_nested")
    monkeypatch.setattr(MountedServerProvider, "_resolve_service", lambda _self: _FakeChildService())

    tools = await provider.list_tools()
    assert [(t.name, t.tags, t.version, t.source_provider) for t in tools] == [
        ("t1", ("alpha",), "1.0.0", "mounted_nested"),
        ("t2", ("beta",), "2.0.0", "mounted_nested"),
    ]
    resources = await provider.list_resources()
    assert [(r.uri, r.tags, r.version, r.source_provider) for r in resources] == [
        ("child://r1", ("docs",), "1.1.0", "mounted_nested"),
    ]
    templates = await provider.list_resource_templates()
    assert [(t.uri_template, t.tags, t.source_provider) for t in templates] == [
        ("child://r/{item_id}", ("docs",), "mounted_nested"),
    ]
    prompts = await provider.list_prompts()
    assert [(p.name, p.tags, p.version, p.source_provider) for p in prompts] == [
        ("p1", ("ops",), "3.0.0", "mounted_nested"),
    ]

    caller_ctx = MCPRequestContext(
        client_id="client-7",
        owner_id="user:7",
        meta=MappingProxyType({"trace": "abc"}),
    )
    await provider.call_tool("t1", {"x": 1}, caller_ctx, version="1.0.0")
    await provider.read_resource("child://r1", caller_ctx, version="1.1.0")
    await provider.get_prompt("p1", {"k": "v"}, caller_ctx, version="3.0.0")

    assert len(captured_calls) == 3
    assert [(params["_meta"][VERSION_META_KEY], params["_meta"]["trace"]) for _, params, _ in captured_calls] == [
        ("1.0.0", "abc"),
        ("1.1.0", "abc"),
        ("3.0.0", "abc"),
    ]
    assert all(
        child_ctx.client_id == "client-7"
        and child_ctx.owner_id == "user:7"
        and isinstance(child_ctx.meta, MappingProxyType)
        and child_ctx.meta["trace"] == "abc"
        for _, _, child_ctx in captured_calls
    )
    assert [child_ctx.meta[VERSION_META_KEY] for _, _, child_ctx in captured_calls if child_ctx.meta is not None] == [
        "1.0.0",
        "1.1.0",
        "3.0.0",
    ]
    assert caller_ctx.meta is not None
    assert VERSION_META_KEY not in caller_ctx.meta

    await provider.close()
    assert closed_events == ["first", "second"]


@pytest.mark.asyncio
async def test_mounted_server_provider_accepts_attached_plugin_and_rejects_unattached() -> None:
    """`MountedServerProvider` wraps attached `LitestarMCP` plugins and fails cleanly if unattached."""
    unattached = LitestarMCP()
    unattached_provider = MountedServerProvider(unattached, name="detached")
    with pytest.raises(RuntimeError, match="not attached"):
        await unattached_provider.list_tools()

    with pytest.raises(TypeError, match="MountedServerProvider requires"):
        MountedServerProvider(cast("Any", "not-a-server"))

    @get("/ping", opt={"mcp_tool": "ping_route"})
    async def ping_route() -> dict[str, str]:
        return {"pong": "yes"}

    plugin = LitestarMCP()
    Litestar(route_handlers=[ping_route], plugins=[plugin])
    attached_provider = MountedServerProvider(plugin, name="plugin_child")
    tools = await attached_provider.list_tools()
    assert [tool.name for tool in tools] == ["ping_route"]
    result = await attached_provider.call_tool("ping_route", {})
    assert json.loads(result["content"][0]["text"]) == {"pong": "yes"}


def _build_proxy_rpc_handler() -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Build a scripted JSON-RPC responder covering paginated listings and calls."""

    def list_tools(params: dict[str, Any]) -> dict[str, Any]:
        if params.get("cursor") is None:
            return {
                "tools": [
                    {
                        "name": "search",
                        "description": "Search docs",
                        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                        "_meta": {VERSION_META_KEY: "2.0.0", "custom": True},
                    }
                ],
                "nextCursor": "page-2",
            }
        return {
            "tools": [
                {
                    "name": "summarize",
                    "description": "Summarize",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ],
            "nextCursor": "page-2",
        }

    def list_resources(params: dict[str, Any]) -> dict[str, Any]:
        if params.get("cursor") is None:
            return {
                "resources": [
                    {
                        "uri": "remote://a",
                        "name": "a",
                        "mimeType": "text/plain",
                        "_meta": {VERSION_META_KEY: "1.0.0"},
                    }
                ],
                "nextCursor": "r-2",
            }
        return {"resources": [{"uri": "remote://b", "name": "b"}]}

    def call_tool(params: dict[str, Any]) -> dict[str, Any]:
        if params["name"] == "soft_error":
            return {"content": [{"type": "text", "text": "downstream tool failed"}], "isError": True}
        if params["name"] == "coded_error":
            msg = "bad arguments"
            raise MCPClientError(msg, code=INVALID_PARAMS, data={"field": "q"})
        if params["name"] == "uncoded_error":
            msg = "transport failure"
            raise MCPClientError(msg)
        return {
            "content": [{"type": "text", "text": '{"ok": true}'}],
            "structuredContent": {"ok": True},
            "isError": False,
            "_meta": {"upstream": "remote"},
        }

    dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "tools/list": list_tools,
        "resources/list": list_resources,
        "resources/templates/list": lambda _params: {
            "resourceTemplates": [
                {
                    "uriTemplate": "remote://items/{item_id}",
                    "name": "item_tpl",
                    "_meta": {VERSION_META_KEY: "1.5.0"},
                }
            ]
        },
        "prompts/list": lambda _params: {
            "prompts": [
                {
                    "name": "review",
                    "description": "Review code",
                    "arguments": [{"name": "diff", "required": True}],
                    "_meta": {VERSION_META_KEY: "3.1.0"},
                }
            ]
        },
        "tools/call": call_tool,
        "resources/read": lambda params: {
            "contents": [{"uri": params["uri"], "mimeType": "text/plain", "text": "hello"}]
        },
        "prompts/get": lambda _params: {
            "messages": [{"role": "user", "content": {"type": "text", "text": "prompt body"}}]
        },
    }

    def handle_rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return dispatch[method](params)

    return handle_rpc


@pytest.mark.asyncio
async def test_proxy_provider_paginates_listings_and_extracts_versions() -> None:
    """`ProxyProvider` follows `nextCursor` with cycle detection and extracts `VERSION_META_KEY`."""
    fake_client = _FakeRemoteClient(_build_proxy_rpc_handler())
    assert isinstance(fake_client, RemoteMCPClient)
    assert isinstance(MCPStreamableHTTPClient("https://api.example.com/mcp"), RemoteMCPClient)

    proxy = ProxyProvider(fake_client, name="remote_api")
    assert isinstance(proxy, Provider)
    assert proxy.name == "remote_api"

    tools = await proxy.list_tools()
    assert [tool.name for tool in tools] == ["search", "summarize"]
    assert tools[0].version == "2.0.0"
    assert tools[0].source_provider == "remote_api"
    assert tools[0].original_name == "search"
    assert tools[1].version is None

    resources = await proxy.list_resources()
    assert [res.uri for res in resources] == ["remote://a", "remote://b"]
    assert resources[0].version == "1.0.0"

    templates = await proxy.list_resource_templates()
    assert [tpl.uri_template for tpl in templates] == ["remote://items/{item_id}"]
    assert templates[0].version == "1.5.0"

    prompts = await proxy.list_prompts()
    assert [prompt.name for prompt in prompts] == ["review"]
    assert prompts[0].version == "3.1.0"


@pytest.mark.asyncio
async def test_proxy_provider_forwards_calls_versions_errors_and_close() -> None:
    """`ProxyProvider` preserves `structuredContent`/`isError`, attaches version `_meta`, and maps errors."""
    fake_client = _FakeRemoteClient(_build_proxy_rpc_handler())
    closed_count = 0

    async def on_close() -> None:
        nonlocal closed_count
        closed_count += 1

    proxy = ProxyProvider(fake_client, name="remote_api", on_close=on_close)

    call_out = await proxy.call_tool("search", {"q": "mcp"}, version="2.0.0")
    assert call_out == {
        "content": [{"type": "text", "text": '{"ok": true}'}],
        "structuredContent": {"ok": True},
        "isError": False,
        "_meta": {"upstream": "remote"},
    }
    assert fake_client.calls[-1] == (
        "tools/call",
        {"name": "search", "arguments": {"q": "mcp"}, "_meta": {VERSION_META_KEY: "2.0.0"}},
    )

    soft_err = await proxy.call_tool("soft_error", {})
    assert soft_err == {"content": [{"type": "text", "text": "downstream tool failed"}], "isError": True}

    with pytest.raises(JSONRPCErrorException) as coded_exc:
        await proxy.call_tool("coded_error", {})
    assert coded_exc.value.error.code == INVALID_PARAMS
    assert coded_exc.value.error.message == "bad arguments"
    assert coded_exc.value.error.data == {"field": "q"}

    with pytest.raises(MCPClientError, match="transport failure"):
        await proxy.call_tool("uncoded_error", {})

    read_out = await proxy.read_resource("remote://a", version="1.0.0")
    assert read_out["contents"][0]["text"] == "hello"
    assert fake_client.calls[-1] == ("resources/read", {"uri": "remote://a", "_meta": {VERSION_META_KEY: "1.0.0"}})

    prompt_out = await proxy.get_prompt("review", {"diff": "+1"}, version="3.1.0")
    assert prompt_out["messages"][0]["content"]["text"] == "prompt body"
    assert fake_client.calls[-1] == (
        "prompts/get",
        {"name": "review", "arguments": {"diff": "+1"}, "_meta": {VERSION_META_KEY: "3.1.0"}},
    )

    await proxy.close()
    await proxy.close()
    assert closed_count == 1


@pytest.mark.asyncio
async def test_proxy_provider_factory_lifecycle_and_page_cap() -> None:
    """`ProxyProvider` opens client factory once per operation and enforces the 1,000-page cap."""
    factory_opens: list[str | None] = []
    page_counter = 0

    def infinite_pages(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal page_counter
        page_counter += 1
        return {
            "tools": [{"name": f"tool_{page_counter}"}],
            "nextCursor": f"cursor-{page_counter}",
        }

    @contextlib.asynccontextmanager
    async def client_factory(ctx: MCPRequestContext | None) -> AsyncIterator[RemoteMCPClient]:
        factory_opens.append(ctx.owner_id if ctx is not None else None)
        yield _FakeRemoteClient(infinite_pages)

    proxy = ProxyProvider(client_factory, name="capped")
    tools = await proxy.list_tools(MCPRequestContext(client_id="c1", owner_id="owner-9"))
    assert len(tools) == 1000
    assert factory_opens == ["owner-9"]

    with pytest.raises(TypeError, match="ProxyProvider requires"):
        ProxyProvider(cast("Any", 12345))


@pytest.mark.asyncio
async def test_scoped_provider_passthrough_and_validation() -> None:
    """`ScopedProvider` passes through without loading transforms when empty and rejects bad inputs."""
    simple = _SimpleProvider("simple")
    passthrough = ScopedProvider(simple)
    assert isinstance(passthrough, Provider)
    assert passthrough.name == "simple"
    assert passthrough.provider is simple
    assert passthrough.transforms == ()

    assert [t.name for t in await passthrough.list_tools()] == ["ping"]
    assert [r.uri for r in await passthrough.list_resources()] == ["simple://item"]
    assert [tpl.uri_template for tpl in await passthrough.list_resource_templates()] == ["simple://items/{item_id}"]
    assert [p.name for p in await passthrough.list_prompts()] == ["greet"]

    await passthrough.call_tool("ping", {"a": 1}, version="1.0.0", exact_version=True)
    await passthrough.read_resource("simple://item", version="1.0.0", exact_version=True)
    await passthrough.get_prompt("greet", {"who": "world"}, version="1.0.0", exact_version=True)
    assert simple.tool_calls == [("ping", {"a": 1}, "1.0.0")]
    assert simple.resource_reads == [("simple://item", "1.0.0")]
    assert simple.prompt_gets == [("greet", {"who": "world"}, "1.0.0")]

    await passthrough.close()
    assert simple.closed is True

    with pytest.raises(TypeError, match="ScopedProvider requires"):
        ScopedProvider(cast("Any", "not-a-provider"))
    with pytest.raises(TypeError, match="transforms must be a sequence"):
        ScopedProvider(simple, cast("Any", "invalid"))


def _make_fake_transforms_module(pipeline_events: list[str]) -> types.ModuleType:
    """Create a synthetic `litestar_mcp.mcp.transforms` module recording pipeline invocations."""
    fake_transforms_mod = types.ModuleType("litestar_mcp.mcp.transforms")

    class FakeTransform:
        pass

    async def fake_apply_tool(
        transforms: Sequence[Any], items: Sequence[ToolDescriptor], ctx: Any
    ) -> list[ToolDescriptor]:
        pipeline_events.append("apply_tool")
        return [ToolDescriptor(name=f"ns_{d.name}") for d in items]

    async def fake_apply_resource(
        transforms: Sequence[Any], items: Sequence[ResourceDescriptor], ctx: Any
    ) -> list[ResourceDescriptor]:
        pipeline_events.append("apply_resource")
        return list(items)

    async def fake_apply_template(
        transforms: Sequence[Any], items: Sequence[ResourceTemplateDescriptor], ctx: Any
    ) -> list[ResourceTemplateDescriptor]:
        pipeline_events.append("apply_template")
        return list(items)

    async def fake_apply_prompt(
        transforms: Sequence[Any], items: Sequence[PromptDescriptor], ctx: Any
    ) -> list[PromptDescriptor]:
        pipeline_events.append("apply_prompt")
        return list(items)

    async def fake_run_tool(
        transforms: Sequence[Any],
        name: str,
        arguments: dict[str, Any],
        ctx: Any,
        terminal: Callable[..., Awaitable[dict[str, Any]]],
        *,
        list_tools: Any = None,
    ) -> dict[str, Any]:
        assert callable(list_tools)
        assert ctx is not None
        assert ctx.meta[VERSION_META_KEY] == "2.0.0"
        pipeline_events.append("run_tool")
        return await terminal(name.removeprefix("ns_"), arguments, ctx, None, True)

    async def fake_run_resource(
        transforms: Sequence[Any],
        uri: str,
        ctx: Any,
        terminal: Callable[..., Awaitable[dict[str, Any]]],
        *,
        list_resources: Any = None,
        list_resource_templates: Any = None,
    ) -> dict[str, Any]:
        assert callable(list_resources)
        assert callable(list_resource_templates)
        pipeline_events.append("run_resource")
        return await terminal(uri, ctx, "1.0.0", True)

    async def fake_run_prompt(
        transforms: Sequence[Any],
        name: str,
        arguments: dict[str, str],
        ctx: Any,
        terminal: Callable[..., Awaitable[dict[str, Any]]],
        *,
        list_prompts: Any = None,
    ) -> dict[str, Any]:
        assert callable(list_prompts)
        pipeline_events.append("run_prompt")
        return await terminal(name, arguments, ctx, "3.0.0", True)

    setattr(fake_transforms_mod, "Transform", FakeTransform)
    setattr(fake_transforms_mod, "apply_tool_transforms", fake_apply_tool)
    setattr(fake_transforms_mod, "apply_resource_transforms", fake_apply_resource)
    setattr(fake_transforms_mod, "apply_template_transforms", fake_apply_template)
    setattr(fake_transforms_mod, "apply_prompt_transforms", fake_apply_prompt)
    setattr(fake_transforms_mod, "run_tool_call_pipeline", fake_run_tool)
    setattr(fake_transforms_mod, "run_resource_read_pipeline", fake_run_resource)
    setattr(fake_transforms_mod, "run_prompt_get_pipeline", fake_run_prompt)
    return fake_transforms_mod


@pytest.mark.asyncio
async def test_scoped_provider_lazy_transform_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ScopedProvider` lazily invokes `litestar_mcp.mcp.transforms` helpers and forwards version selection."""
    recorded_local: list[tuple[str, str, str | None, bool]] = []

    async def local_list_tools(ctx: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        return [ToolDescriptor(name="search")]

    async def local_call_tool(
        name: str,
        arguments: dict[str, Any],
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_local.append(("tool", name, version, exact_version))
        return {"content": [{"type": "text", "text": f"{name}:{version}:{exact_version}"}], "isError": False}

    async def local_read_resource(
        uri: str,
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_local.append(("resource", uri, version, exact_version))
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"{version}:{exact_version}"}]}

    async def local_get_prompt(
        name: str,
        arguments: dict[str, str],
        ctx: MCPRequestContext | None,
        version: str | None,
        exact_version: bool,
    ) -> dict[str, Any]:
        recorded_local.append(("prompt", name, version, exact_version))
        return {"messages": [{"role": "user", "content": {"type": "text", "text": f"{version}:{exact_version}"}}]}

    local = LocalProvider(
        name="local_wrapped",
        list_tools=local_list_tools,
        call_tool=local_call_tool,
        read_resource=local_read_resource,
        get_prompt=local_get_prompt,
    )

    pipeline_events: list[str] = []
    fake_transforms = _make_fake_transforms_module(pipeline_events)
    monkeypatch.setitem(sys.modules, "litestar_mcp.mcp.transforms", fake_transforms)

    transform_stub = fake_transforms.Transform()
    scoped = ScopedProvider(local, transforms=(transform_stub,), name="scoped_local")
    assert scoped.name == "scoped_local"
    assert [t.name for t in await scoped.list_tools()] == ["ns_search"]
    await scoped.list_resources()
    await scoped.list_resource_templates()
    await scoped.list_prompts()
    await scoped.call_tool("ns_search", {}, version="2.0.0")
    await scoped.read_resource("local://doc")
    await scoped.get_prompt("ask", {})

    assert pipeline_events == [
        "apply_tool",
        "apply_resource",
        "apply_template",
        "apply_prompt",
        "run_tool",
        "run_resource",
        "run_prompt",
    ]
    assert recorded_local == [
        ("tool", "search", None, True),
        ("resource", "local://doc", "1.0.0", True),
        ("prompt", "ask", "3.0.0", True),
    ]


def test_network_and_providers_import_cycle_free() -> None:
    """`_network` and `providers` stay cycle-free and never eagerly load heavy or optional modules."""
    repo_root = Path(__file__).resolve().parents[2]
    network_tree = ast.parse((repo_root / "litestar_mcp" / "mcp" / "_network.py").read_text(encoding="utf-8"))
    providers_tree = ast.parse((repo_root / "litestar_mcp" / "mcp" / "providers.py").read_text(encoding="utf-8"))

    def top_level_imports(tree: ast.Module) -> set[str]:
        imported: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.add(node.module)
        return imported

    assert top_level_imports(network_tree) == {
        "ipaddress",
        "socket",
        "urllib.parse",
        "anyio.to_thread",
        "msgspec",
        "litestar_mcp.core.exceptions",
    }

    forbidden_top_level = {
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.plugin",
        "litestar_mcp.mcp.app",
        "litestar_mcp.mcp.routes",
        "litestar_mcp.mcp.client",
        "litestar_mcp.mcp.registry",
        "litestar_mcp.mcp.transforms",
    }
    assert not (top_level_imports(providers_tree) & forbidden_top_level)

    watched = ("litestar_mcp.mcp._network", "litestar_mcp.mcp.providers", "litestar_mcp.mcp.transforms")
    saved = {name: sys.modules.pop(name) for name in watched if name in sys.modules}
    try:
        before = set(sys.modules)
        importlib.import_module("litestar_mcp.mcp._network")
        importlib.import_module("litestar_mcp.mcp.providers")
        added = set(sys.modules) - before
        assert "litestar_mcp.mcp.transforms" not in sys.modules
        optional_extras = {"a2a", "google.genai", "litestar_queues", "opentelemetry", "jwt", "websockets"}
        assert not (optional_extras & added)
    finally:
        sys.modules.update(saved)


@pytest.mark.parametrize("bad_transform", [object(), 123, "not-a-transform", lambda x: x])
def test_scoped_provider_rejects_invalid_transform_elements(bad_transform: Any) -> None:
    """`ScopedProvider.__init__` raises `TypeError` when any transform item fails `Transform` protocol."""
    simple = _SimpleProvider("simple")
    with pytest.raises(TypeError, match="Transform"):
        ScopedProvider(simple, transforms=(bad_transform,))


def _build_exact_version_child(*, include_unversioned: bool) -> MCP:
    """Construct a child MCP server with `2.0.0` primitives and optional unversioned counterparts."""
    child = MCP(f"child-{'both' if include_unversioned else 'v2'}", logging_config=None)

    if include_unversioned:

        @child.tool("op")
        def op_unversioned() -> str:
            return "tool-unversioned"

        @child.resource("child://doc", name="doc")
        def doc_unversioned() -> str:
            return "res-unversioned"

        @child.resource("child://items/{item_id}", name="item")
        def tpl_unversioned(item_id: str) -> str:
            return f"tpl-unversioned:{item_id}"

        @child.prompt("ask")
        def ask_unversioned() -> str:
            return "prompt-unversioned"

    @child.tool("op", version="2.0.0")
    def op_v2() -> str:
        return "tool-v2"

    @child.resource("child://doc", name="doc", version="2.0.0")
    def doc_v2() -> str:
        return "res-v2"

    @child.resource("child://items/{item_id}", name="item", version="2.0.0")
    def tpl_v2(item_id: str) -> str:
        return f"tpl-v2:{item_id}"

    @child.prompt("ask", version="2.0.0")
    def ask_v2() -> str:
        return "prompt-v2"

    return child


async def _invoke_mounted_exact_unversioned(
    provider: MountedServerProvider,
    kind: str,
    caller_ctx: MCPRequestContext,
) -> dict[str, Any]:
    if kind == "tool":
        return await provider.call_tool("op", {}, caller_ctx, version=None, exact_version=True)
    if kind == "resource":
        return await provider.read_resource("child://doc", caller_ctx, version=None, exact_version=True)
    if kind == "template":
        return await provider.read_resource("child://items/9", caller_ctx, version=None, exact_version=True)
    return await provider.get_prompt("ask", {}, caller_ctx, version=None, exact_version=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt"])
async def test_mounted_server_provider_exact_version_never_falls_back(kind: str) -> None:
    """`MountedServerProvider` honors `(version=None, exact_version=True)` across tools, resources, and prompts."""
    caller_ctx = MCPRequestContext(client_id="c1", owner_id="u1", meta=MappingProxyType({VERSION_META_KEY: "2.0.0"}))
    both_provider = MountedServerProvider(_build_exact_version_child(include_unversioned=True), name="both")
    res = await _invoke_mounted_exact_unversioned(both_provider, kind, caller_ctx)

    expected_by_kind = {
        "tool": lambda r: r["content"][0]["text"] == "tool-unversioned",
        "resource": lambda r: r["contents"][0]["text"] == "res-unversioned",
        "template": lambda r: r["contents"][0]["text"] == "tpl-unversioned:9",
        "prompt": lambda r: r["messages"][0]["content"]["text"] == "prompt-unversioned",
    }
    assert expected_by_kind[kind](res)

    only_v2_provider = MountedServerProvider(_build_exact_version_child(include_unversioned=False), name="only_v2")
    assert len(await only_v2_provider.list_tools()) == 1
    assert len(await only_v2_provider.list_resource_templates()) == 1
    assert len(await only_v2_provider.list_prompts()) == 1

    with pytest.raises(JSONRPCErrorException) as exc_info:
        await _invoke_mounted_exact_unversioned(only_v2_provider, kind, caller_ctx)
    assert exc_info.value.error.code == INVALID_PARAMS

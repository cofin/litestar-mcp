"""End-to-end Streamable HTTP integration tests for MCP composition, transforms, and request _meta."""

import asyncio
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import httpx2
import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency
from litestar.params import FromQuery
from litestar.testing import AsyncTestClient, TestClient

from litestar_mcp import (
    MCP,
    Elicit,
    LitestarMCP,
    MCPConfig,
    MCPRequestContext,
    MCPRequestStateConfig,
    Resolve,
    mcp_tool,
)
from litestar_mcp.core.jsonrpc import INVALID_PARAMS
from litestar_mcp.core.serialization import decode_json, from_json
from litestar_mcp.mcp._network import URLPolicyError
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.codemode import CodeMode, CodeModeConfig
from litestar_mcp.mcp.content import MCPInputRequiredResult
from litestar_mcp.mcp.providers import VERSION_META_KEY, ToolDescriptor
from litestar_mcp.mcp.proxy import HeaderForwardingPolicy
from litestar_mcp.mcp.routes import (
    HEADER_MISMATCH,
    MCP_METHOD_HEADER,
    MCP_NAME_FIELDS,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION,
    MCP_PROTOCOL_VERSION_HEADER,
    MCP_SESSION_ID_HEADER,
    encode_mcp_header_value,
)
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transforms import BaseTransform, ToolTransform, VersionFilter, Visibility
from tests.conftest import NO_LOGGING_KWARGS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_PLACEHOLDER_TOKEN = "test-token-placeholder"


def _modern_envelope(
    method: "str",
    params: "dict[str, Any] | None" = None,
    *,
    msg_id: "int | str" = 1,
    headers: "dict[str, str] | None" = None,
) -> "tuple[dict[str, Any], dict[str, str]]":
    """Build JSON-RPC payload and `2026-07-28` headers preserving custom `params._meta` entries."""
    request_params = dict(params or {})
    existing_meta = request_params.get("_meta")
    merged_meta: dict[str, Any] = {
        "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "composition-test", "version": "1.0"},
    }
    if isinstance(existing_meta, dict):
        merged_meta.update(existing_meta)
    request_params["_meta"] = merged_meta

    request_headers: dict[str, str] = {
        **(headers or {}),
        "Accept": "application/json, text/event-stream",
        MCP_PROTOCOL_VERSION_HEADER: MCP_PROTOCOL_VERSION,
        MCP_METHOD_HEADER: method,
    }
    name_field = MCP_NAME_FIELDS.get(method)
    if name_field is not None and isinstance(request_params.get(name_field), str):
        request_headers[MCP_NAME_HEADER] = encode_mcp_header_value(request_params[name_field])
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": request_params}
    return body, request_headers


def _post_modern(
    client: "TestClient[Any]",
    method: "str",
    params: "dict[str, Any] | None" = None,
    *,
    msg_id: "int | str" = 1,
    headers: "dict[str, str] | None" = None,
) -> "Any":
    """Send a stateless `2026-07-28` MCP JSON-RPC request via `TestClient`."""
    body, request_headers = _modern_envelope(method, params, msg_id=msg_id, headers=headers)
    return client.post("/mcp", json=body, headers=request_headers)


async def _post_modern_async(
    client: "AsyncTestClient[Any]",
    method: "str",
    params: "dict[str, Any] | None" = None,
    *,
    msg_id: "int | str" = 1,
    headers: "dict[str, str] | None" = None,
) -> "Any":
    """Send a stateless `2026-07-28` MCP JSON-RPC request via `AsyncTestClient`."""
    body, request_headers = _modern_envelope(method, params, msg_id=msg_id, headers=headers)
    return await client.post("/mcp", json=body, headers=request_headers)


def _assert_frozen_meta_payload(meta: "Mapping[str, Any] | None") -> "str":
    """Assert `meta` is deeply frozen and return the nested label string."""
    assert isinstance(meta, MappingProxyType)
    with pytest.raises(TypeError):
        cast("Any", meta)["injected"] = True
    payload = meta["example.org/payload"]
    assert isinstance(payload, MappingProxyType)
    entries = payload["items"]
    assert isinstance(entries, tuple)
    first = entries[0]
    assert isinstance(first, MappingProxyType)
    with pytest.raises(TypeError):
        cast("Any", first)["label"] = "mutated"
    return str(first["label"])


class _MetaObservingTransform(BaseTransform):
    """Test transform recording frozen `context.meta` labels observed during `tools/list`."""

    def __init__(self) -> "None":
        self.observed_labels: list[str] = []

    async def transform_tools(
        self,
        tools: "Sequence[ToolDescriptor]",
        context: "MCPRequestContext | None",
    ) -> "list[ToolDescriptor]":
        assert context is not None
        self.observed_labels.append(_assert_frozen_meta_payload(context.meta))
        return list(tools)


@pytest.mark.parametrize(
    ("method", "use_progress"),
    [
        ("tools/call", False),
        ("resources/read", False),
        ("prompts/get", False),
        ("tools/list", False),
        ("resources/read", True),
        ("prompts/get", True),
    ],
)
def test_request_meta_frozen_across_rpc_methods(method: "str", use_progress: "bool") -> "None":
    """Verify `MCPRequestContext.meta` receives deeply frozen `params._meta` across RPCs and SSE progress."""
    server = MCP("meta-rpcs", logging_config=None)
    observer = _MetaObservingTransform()
    server.add_transform(observer)

    @server.tool("inspect_tool")
    def inspect_tool(mcp_context: MCPRequestContext) -> "dict[str, str]":
        label = _assert_frozen_meta_payload(mcp_context.meta)
        return {"label": label}

    @server.resource("inspect://meta", name="inspect_res")
    def inspect_res(mcp_context: NamedDependency[MCPRequestContext]) -> "str":
        return _assert_frozen_meta_payload(mcp_context.meta)

    @server.prompt("inspect_prompt")
    def inspect_prompt(mcp_context: MCPRequestContext) -> "str":
        return _assert_frozen_meta_payload(mcp_context.meta)

    meta_payload: dict[str, Any] = {"example.org/payload": {"items": [{"label": f"tag-{method}"}]}}
    if use_progress:
        meta_payload["progressToken"] = f"tok-{method}"

    params_by_method: dict[str, dict[str, Any]] = {
        "tools/call": {"name": "inspect_tool", "arguments": {}, "_meta": meta_payload},
        "resources/read": {"uri": "inspect://meta", "_meta": meta_payload},
        "prompts/get": {"name": "inspect_prompt", "arguments": {}, "_meta": meta_payload},
        "tools/list": {"_meta": meta_payload},
    }

    with TestClient(app=server.app) as client:
        if use_progress:
            body, headers = _modern_envelope(method, params_by_method[method])
            with client.stream("POST", "/mcp", json=body, headers=headers) as resp:
                assert resp.status_code == 200
                frames = [
                    from_json(line.removeprefix("data:").strip())
                    for line in resp.iter_lines()
                    if line.startswith("data:")
                ]
            payload = frames[-1]
        else:
            resp = _post_modern(client, method, params_by_method[method])
            assert resp.status_code == 200
            payload = resp.json()

    expected = f"tag-{method}"
    if method == "tools/call":
        assert from_json(payload["result"]["content"][0]["text"]) == {"label": expected}
    elif method == "resources/read":
        assert payload["result"]["contents"][0]["text"] == expected
    elif method == "prompts/get":
        assert payload["result"]["messages"][0]["content"]["text"] == expected
    else:
        assert observer.observed_labels == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["tools/call", "resources/read", "prompts/get"])
@pytest.mark.parametrize("case", ["absent", "empty", "invalid_none"])
async def test_request_meta_absent_empty_and_invalid_across_rpcs(method: "str", case: "str") -> "None":
    """Verify absent `_meta` stays `None`, empty `{}` freezes to empty proxy, and `None` fails with `INVALID_PARAMS`."""
    server = MCP("meta-edge-cases", logging_config=None)

    def _describe_meta(mcp_context: MCPRequestContext) -> "str":
        meta = mcp_context.meta
        if meta is None:
            return "NONE"
        assert isinstance(meta, MappingProxyType)
        with pytest.raises(TypeError):
            cast("Any", meta)["k"] = "v"
        return f"DICT:{len(meta)}"

    @server.tool("check_tool")
    def check_tool(mcp_context: MCPRequestContext) -> "str":
        return _describe_meta(mcp_context)

    @server.resource("check://meta", name="check_res")
    def check_res(mcp_context: NamedDependency[MCPRequestContext]) -> "str":
        return _describe_meta(mcp_context)

    @server.prompt("check_prompt")
    def check_prompt(mcp_context: MCPRequestContext) -> "str":
        return _describe_meta(mcp_context)

    base_params: dict[str, dict[str, Any]] = {
        "tools/call": {"name": "check_tool", "arguments": {}},
        "resources/read": {"uri": "check://meta"},
        "prompts/get": {"name": "check_prompt", "arguments": {}},
    }
    params = dict(base_params[method])
    if case == "empty":
        params["_meta"] = {}
    elif case == "invalid_none":
        params["_meta"] = None

    async with (
        AsyncTestClient(app=server.app),
        httpx2.AsyncClient(transport=ASGIStreamingTransport(server.app), base_url="http://testserver") as http_client,
    ):
        init_resp = await http_client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "legacy-test", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        session_id = init_resp.headers[MCP_SESSION_ID_HEADER.lower()]
        session_headers = {
            "Accept": "application/json, text/event-stream",
            MCP_PROTOCOL_VERSION_HEADER: "2025-11-25",
            MCP_SESSION_ID_HEADER: session_id,
        }
        try:
            rpc_resp = await http_client.post(
                "/mcp",
                headers=session_headers,
                json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
            )
            data = rpc_resp.json()
        finally:
            await http_client.delete("/mcp", headers=session_headers)

    if case == "invalid_none":
        assert rpc_resp.status_code == 400
        assert data["error"]["code"] == INVALID_PARAMS
        return

    assert rpc_resp.status_code == 200
    expected = "NONE" if case == "absent" else "DICT:0"
    if method == "tools/call":
        assert data["result"]["content"][0]["text"] == expected
    elif method == "resources/read":
        assert data["result"]["contents"][0]["text"] == expected
    else:
        assert data["result"]["messages"][0]["content"]["text"] == expected


def test_param_header_validation_skipped_when_transforms_active() -> "None":
    """Verify `_param_header_error` stays active without transforms and skips leakage when transforms run."""

    @mcp_tool(
        "vault_read",
        input_schema={
            "type": "object",
            "properties": {"key": {"type": "string", "x-mcp-header": "Vault-Key"}},
            "required": ["key"],
        },
    )
    @get("/vault", tags=["secret"], sync_to_thread=False)
    def vault_read(key: FromQuery[str]) -> "dict[str, str]":
        return {"secret": key}

    @mcp_tool(
        "raw_lookup",
        input_schema={
            "type": "object",
            "properties": {"raw_id": {"type": "string", "x-mcp-header": "Item-Id"}},
            "required": ["raw_id"],
        },
    )
    @get("/lookup", tags=["public"], sync_to_thread=False)
    def raw_lookup(raw_id: FromQuery[str]) -> "dict[str, str]":
        return {"found": raw_id}

    plain_app = Litestar(route_handlers=[vault_read, raw_lookup], plugins=[LitestarMCP()], **NO_LOGGING_KWARGS)
    with TestClient(app=plain_app) as plain_client:
        mismatch_resp = _post_modern(
            plain_client,
            "tools/call",
            {"name": "vault_read", "arguments": {"key": "k1"}},
        )
        assert mismatch_resp.status_code == 400
        assert mismatch_resp.json()["error"]["code"] == HEADER_MISMATCH

    transformed_config = MCPConfig(
        transforms=[
            Visibility.deny(tags=["secret"]),
            ToolTransform("raw_lookup", name="public_lookup", arg_renames={"raw_id": "item_key"}),
        ]
    )
    transformed_app = Litestar(
        route_handlers=[vault_read, raw_lookup],
        plugins=[LitestarMCP(transformed_config)],
        **NO_LOGGING_KWARGS,
    )
    with TestClient(app=transformed_app) as transformed_client:
        hidden_resp = _post_modern(
            transformed_client,
            "tools/call",
            {"name": "vault_read", "arguments": {"key": "k1"}},
        )
        assert hidden_resp.status_code == 400
        assert hidden_resp.json()["error"]["code"] == INVALID_PARAMS

        renamed_resp = _post_modern(
            transformed_client,
            "tools/call",
            {"name": "public_lookup", "arguments": {"item_key": "item-9"}},
        )
        assert renamed_resp.status_code == 200
        assert from_json(renamed_resp.json()["result"]["content"][0]["text"]) == {"found": "item-9"}


@pytest.mark.parametrize(
    "transform_kind",
    ["visibility", "version_filter", "visibility_and_version"],
)
def test_param_header_validation_enforced_with_non_reshaping_transforms(transform_kind: "str") -> "None":
    """Verify `Mcp-Param-*` validation still runs when only `Visibility` or `VersionFilter` transforms are active."""

    @mcp_tool(
        "item_lookup",
        version="1.0.0",
        input_schema={
            "type": "object",
            "properties": {"item_id": {"type": "string", "x-mcp-header": "Item-Id"}},
            "required": ["item_id"],
        },
    )
    @get("/item-lookup", tags=["public"], sync_to_thread=False)
    def item_lookup(item_id: FromQuery[str]) -> "dict[str, str]":
        return {"found": item_id}

    transforms_by_kind: dict[str, list[Any]] = {
        "visibility": [Visibility.allow(tags=["public"])],
        "version_filter": [VersionFilter(min_version="1.0.0")],
        "visibility_and_version": [Visibility.allow(tags=["public"]), VersionFilter(min_version="1.0.0")],
    }
    app = Litestar(
        route_handlers=[item_lookup],
        plugins=[LitestarMCP(MCPConfig(transforms=transforms_by_kind[transform_kind]))],
        **NO_LOGGING_KWARGS,
    )
    with TestClient(app=app) as client:
        mismatch_resp = _post_modern(
            client,
            "tools/call",
            {"name": "item_lookup", "arguments": {"item_id": "item-7"}},
        )
        assert mismatch_resp.status_code == 400
        assert mismatch_resp.json()["error"]["code"] == HEADER_MISMATCH

        valid_resp = _post_modern(
            client,
            "tools/call",
            {"name": "item_lookup", "arguments": {"item_id": "item-7"}},
            headers={"Mcp-Param-Item-Id": "item-7"},
        )
        assert valid_resp.status_code == 200
        assert from_json(valid_resp.json()["result"]["content"][0]["text"]) == {"found": "item-7"}


def test_stateless_2026_codemode_direct_calls_and_hidden_tool_rejection() -> "None":
    """Verify stateless `2026-07-28` `CodeMode` calls succeed with zero prior `tools/list` and hide raw tools."""
    server = MCP("shop-codemode", logging_config=None)

    @server.tool("fetch_price", tags=["pricing"])
    def fetch_price(sku: "str") -> "dict[str, int]":
        """Return base unit price in cents for a SKU."""
        prices = {"widget": 100, "gadget": 250}
        return {"cents": prices[sku]}

    @server.tool("apply_discount", tags=["pricing"])
    def apply_discount(amount: "int", pct: "int") -> "dict[str, int]":
        """Apply a percentage discount to an integer cent amount."""
        return {"discounted": amount - (amount * pct // 100)}

    server.add_transform(CodeMode())

    with TestClient(app=server.app) as client:
        search_resp = _post_modern(
            client,
            "tools/call",
            {"name": "search_tools", "arguments": {"query": "price"}},
            msg_id=1,
        )
        assert search_resp.status_code == 200
        search_data = search_resp.json()["result"]["structuredContent"]
        assert [entry["name"] for entry in search_data["tools"]] == ["fetch_price"]

        schema_resp = _post_modern(
            client,
            "tools/call",
            {"name": "get_tool_schema", "arguments": {"names": ["fetch_price", "apply_discount"]}},
            msg_id=2,
        )
        assert schema_resp.status_code == 200
        schema_data = schema_resp.json()["result"]["structuredContent"]
        assert set(schema_data["schemas"]) == {"fetch_price", "apply_discount"}
        assert schema_data["missing"] == []

        script = (
            'price = await call_tool("fetch_price", {"sku": "widget"})\n'
            'final = await call_tool("apply_discount", {"amount": price["structuredContent"]["cents"], "pct": 20})\n'
            'result = final["structuredContent"]["discounted"]'
        )
        exec_resp = _post_modern(
            client,
            "tools/call",
            {"name": "execute_code", "arguments": {"code": script}},
            msg_id=3,
        )
        assert exec_resp.status_code == 200
        exec_result = exec_resp.json()["result"]
        assert exec_result["isError"] is False
        assert exec_result["structuredContent"] == {"result": 80}

        hidden_resp = _post_modern(
            client,
            "tools/call",
            {"name": "fetch_price", "arguments": {"sku": "widget"}},
            msg_id=4,
        )
        assert hidden_resp.status_code == 400
        assert hidden_resp.json()["error"]["code"] == INVALID_PARAMS


def _build_multitenant_server() -> "MCP":
    """Create a multi-tenant MCP server combining header `Visibility`, tag deny, and `CodeMode`."""
    server = MCP("multi-tenant", logging_config=None)

    @server.tool("admin_audit", tags=["tenant:a"])
    def admin_audit() -> "str":
        return "audit-a"

    @server.tool("admin_detail", tags=["tenant:a"])
    def admin_detail(item: "str") -> "dict[str, str]":
        return {"tenant": "a", "item": item}

    @server.tool("guest_lookup", tags=["tenant:b"])
    def guest_lookup() -> "str":
        return "lookup-b"

    @server.tool("guest_detail", tags=["tenant:b"])
    def guest_detail(item: "str") -> "dict[str, str]":
        return {"tenant": "b", "item": item}

    @server.tool("secret_wipe", tags=["tenant:a", "tenant:b", "secret"])
    def secret_wipe() -> "str":
        return "wiped"

    @server.resource("tenant://a/config", name="tenant_a_cfg", tags=["tenant:a"])
    def tenant_a_cfg() -> "str":
        return "cfg-a"

    @server.resource("tenant://b/config", name="tenant_b_cfg", tags=["tenant:b"])
    def tenant_b_cfg() -> "str":
        return "cfg-b"

    @server.resource("tenant://secret/keys", name="secret_keys", tags=["tenant:a", "tenant:b", "secret"])
    def secret_keys() -> "str":
        return "secret-key-material"

    @server.prompt("admin_brief", tags=["tenant:a"])
    def admin_brief() -> "str":
        return "brief-a"

    @server.prompt("guest_brief", tags=["tenant:b"])
    def guest_brief() -> "str":
        return "brief-b"

    @server.prompt("secret_brief", tags=["tenant:a", "tenant:b", "secret"])
    def secret_brief() -> "str":
        return "brief-secret"

    async def header_predicate(_kind: "str", descriptor: "Any", context: "MCPRequestContext | None") -> "bool":
        await asyncio.sleep(0)
        if context is None or context.request is None:
            return False
        role = context.request.headers.get("x-tenant-role")
        tags = getattr(descriptor, "tags", ())
        if role == "admin":
            return "tenant:a" in tags
        if role == "guest":
            return "tenant:b" in tags
        return False

    server.add_transform(Visibility(header_predicate))
    server.add_transform(Visibility.deny(tags=["secret"]))
    server.add_transform(CodeMode(CodeModeConfig(passthrough_tools=("admin_audit", "guest_lookup", "secret_wipe"))))
    return server


async def _run_tenant_probe(
    client: "AsyncTestClient[Any]",
    *,
    role: "str",
    own_tool: "str",
    other_tool: "str",
    own_hidden: "str",
    own_res: "str",
    other_res: "str",
    own_prompt: "str",
    other_prompt: "str",
) -> "dict[str, Any]":
    """Exercise all list, call, search, resource, and prompt endpoints for one tenant role."""
    hdrs = {"X-Tenant-Role": role}
    listed = (await _post_modern_async(client, "tools/list", headers=hdrs)).json()
    own_call = (
        await _post_modern_async(client, "tools/call", {"name": own_tool, "arguments": {}}, headers=hdrs)
    ).json()
    cross_call = (
        await _post_modern_async(client, "tools/call", {"name": other_tool, "arguments": {}}, headers=hdrs)
    ).json()
    secret_call = (
        await _post_modern_async(client, "tools/call", {"name": "secret_wipe", "arguments": {}}, headers=hdrs)
    ).json()
    hidden_call = (
        await _post_modern_async(client, "tools/call", {"name": own_hidden, "arguments": {"item": "x"}}, headers=hdrs)
    ).json()
    searched = (
        await _post_modern_async(
            client, "tools/call", {"name": "search_tools", "arguments": {"query": ""}}, headers=hdrs
        )
    ).json()
    own_read = (await _post_modern_async(client, "resources/read", {"uri": own_res}, headers=hdrs)).json()
    cross_read = (await _post_modern_async(client, "resources/read", {"uri": other_res}, headers=hdrs)).json()
    secret_read = (
        await _post_modern_async(client, "resources/read", {"uri": "tenant://secret/keys"}, headers=hdrs)
    ).json()
    own_p = (
        await _post_modern_async(client, "prompts/get", {"name": own_prompt, "arguments": {}}, headers=hdrs)
    ).json()
    cross_p = (
        await _post_modern_async(client, "prompts/get", {"name": other_prompt, "arguments": {}}, headers=hdrs)
    ).json()
    secret_p = (
        await _post_modern_async(client, "prompts/get", {"name": "secret_brief", "arguments": {}}, headers=hdrs)
    ).json()
    return {
        "listed": [t["name"] for t in listed["result"]["tools"]],
        "own_call": own_call["result"]["content"][0]["text"],
        "cross_call_code": cross_call["error"]["code"],
        "secret_call_code": secret_call["error"]["code"],
        "hidden_call_code": hidden_call["error"]["code"],
        "searched": {t["name"] for t in searched["result"]["structuredContent"]["tools"]},
        "own_read": own_read["result"]["contents"][0]["text"],
        "cross_read_code": cross_read["error"]["code"],
        "secret_read_code": secret_read["error"]["code"],
        "own_prompt": own_p["result"]["messages"][0]["content"]["text"],
        "cross_prompt_code": cross_p["error"]["code"],
        "secret_prompt_code": secret_p["error"]["code"],
    }


@pytest.mark.asyncio
async def test_concurrent_multitenant_visibility_and_codemode_isolation() -> "None":
    """Verify concurrent admin vs guest callers experience zero cross-tenant leakage across all RPCs."""
    server = _build_multitenant_server()

    async with AsyncTestClient(app=server.app) as client:
        admin_out, guest_out = await asyncio.gather(
            _run_tenant_probe(
                client,
                role="admin",
                own_tool="admin_audit",
                other_tool="guest_lookup",
                own_hidden="admin_detail",
                own_res="tenant://a/config",
                other_res="tenant://b/config",
                own_prompt="admin_brief",
                other_prompt="guest_brief",
            ),
            _run_tenant_probe(
                client,
                role="guest",
                own_tool="guest_lookup",
                other_tool="admin_audit",
                own_hidden="guest_detail",
                own_res="tenant://b/config",
                other_res="tenant://a/config",
                own_prompt="guest_brief",
                other_prompt="admin_brief",
            ),
        )

    assert admin_out["listed"] == ["search_tools", "get_tool_schema", "execute_code", "admin_audit"]
    assert admin_out["own_call"] == "audit-a"
    assert admin_out["cross_call_code"] == INVALID_PARAMS
    assert admin_out["secret_call_code"] == INVALID_PARAMS
    assert admin_out["hidden_call_code"] == INVALID_PARAMS
    assert admin_out["searched"] == {"admin_audit", "admin_detail"}
    assert admin_out["own_read"] == "cfg-a"
    assert admin_out["cross_read_code"] == INVALID_PARAMS
    assert admin_out["secret_read_code"] == INVALID_PARAMS
    assert admin_out["own_prompt"] == "brief-a"
    assert admin_out["cross_prompt_code"] == INVALID_PARAMS
    assert admin_out["secret_prompt_code"] == INVALID_PARAMS

    assert guest_out["listed"] == ["search_tools", "get_tool_schema", "execute_code", "guest_lookup"]
    assert guest_out["own_call"] == "lookup-b"
    assert guest_out["cross_call_code"] == INVALID_PARAMS
    assert guest_out["secret_call_code"] == INVALID_PARAMS
    assert guest_out["hidden_call_code"] == INVALID_PARAMS
    assert guest_out["searched"] == {"guest_detail", "guest_lookup"}
    assert guest_out["own_read"] == "cfg-b"
    assert guest_out["cross_read_code"] == INVALID_PARAMS
    assert guest_out["secret_read_code"] == INVALID_PARAMS
    assert guest_out["own_prompt"] == "brief-b"
    assert guest_out["cross_prompt_code"] == INVALID_PARAMS
    assert guest_out["secret_prompt_code"] == INVALID_PARAMS


@pytest.mark.parametrize("deduplicate", ["all", "highest"])
def test_version_filter_over_http_across_tools_resources_and_prompts(
    deduplicate: "Literal['all', 'highest']",
) -> "None":
    """Verify `VersionFilter` over HTTP honors `params._meta['litestar_mcp/version']` across all three RPCs."""
    server = MCP("versioned-http", logging_config=None)

    @server.tool("search", version="1.0.0")
    def search_v1(query: "str") -> "str":
        return f"search-v1:{query}"

    @server.tool("search", version="2.0.0")
    def search_v2(query: "str") -> "str":
        return f"search-v2:{query}"

    @server.resource("doc://guide", name="guide", version="1.0.0")
    def guide_v1() -> "str":
        return "guide-v1"

    @server.resource("doc://guide", name="guide", version="2.0.0")
    def guide_v2() -> "str":
        return "guide-v2"

    @server.prompt("greet", version="1.0.0")
    def greet_v1(who: "str") -> "str":
        return f"greet-v1:{who}"

    @server.prompt("greet", version="2.0.0")
    def greet_v2(who: "str") -> "str":
        return f"greet-v2:{who}"

    server.add_transform(VersionFilter(deduplicate=deduplicate))

    with TestClient(app=server.app) as client:
        default_tool = _post_modern(client, "tools/call", {"name": "search", "arguments": {"query": "mcp"}})
        default_res = _post_modern(client, "resources/read", {"uri": "doc://guide"})
        default_prompt = _post_modern(client, "prompts/get", {"name": "greet", "arguments": {"who": "Ada"}})

        assert default_tool.status_code == 200
        assert default_tool.json()["result"]["content"][0]["text"] == "search-v2:mcp"
        assert default_res.status_code == 200
        assert default_res.json()["result"]["contents"][0]["text"] == "guide-v2"
        assert default_prompt.status_code == 200
        assert default_prompt.json()["result"]["messages"][0]["content"]["text"] == "greet-v2:Ada"

        v1_meta = {VERSION_META_KEY: "1.0.0"}
        v1_tool = _post_modern(
            client, "tools/call", {"name": "search", "arguments": {"query": "mcp"}, "_meta": v1_meta}
        )
        v1_res = _post_modern(client, "resources/read", {"uri": "doc://guide", "_meta": v1_meta})
        v1_prompt = _post_modern(
            client, "prompts/get", {"name": "greet", "arguments": {"who": "Ada"}, "_meta": v1_meta}
        )

        if deduplicate == "all":
            assert v1_tool.status_code == 200
            assert v1_tool.json()["result"]["content"][0]["text"] == "search-v1:mcp"
            assert v1_res.status_code == 200
            assert v1_res.json()["result"]["contents"][0]["text"] == "guide-v1"
            assert v1_prompt.status_code == 200
            assert v1_prompt.json()["result"]["messages"][0]["content"]["text"] == "greet-v1:Ada"
        else:
            assert v1_tool.status_code == 400
            assert v1_tool.json()["error"]["code"] == INVALID_PARAMS
            assert v1_res.status_code == 400
            assert v1_res.json()["error"]["code"] == INVALID_PARAMS
            assert v1_prompt.status_code == 400
            assert v1_prompt.json()["error"]["code"] == INVALID_PARAMS

        missing_ver = _post_modern(
            client,
            "resources/read",
            {"uri": "doc://guide", "_meta": {VERSION_META_KEY: "9.9.9"}},
        )
        assert missing_ver.status_code == 400
        assert missing_ver.json()["error"]["code"] == INVALID_PARAMS


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_version", ["2026-07-28", "2025-11-25"])
async def test_mount_namespace_tool_transform_and_visibility_across_protocols(protocol_version: "str") -> "None":
    """Verify `MCP.mount` + `ToolTransform` + parent `Visibility` across `2026-07-28` and `2025-11-25`."""
    child = MCP("billing-child", logging_config=None)

    @child.tool("create_charge", tags=["public"])
    def create_charge(customer_id: "str", cents: "int", env: "str" = "sandbox") -> "dict[str, Any]":
        return {"customer": customer_id, "cents": cents, "env": env}

    @child.tool("ledger_reset", tags=["internal"])
    def ledger_reset() -> "str":
        return "reset"

    @child.resource("invoice://summary", name="summary", tags=["public"])
    def invoice_summary() -> "str":
        return "total:450"

    @child.resource("invoice://items/{item_id}", name="invoice_item", tags=["public"])
    def invoice_item(item_id: "str") -> "str":
        return f"line:{item_id}"

    @child.prompt("receipt", tags=["public"])
    def receipt(invoice_id: "str") -> "str":
        return f"Receipt for {invoice_id}"

    parent = MCP("commerce-hub", logging_config=None)

    @parent.tool("health", tags=["public"])
    def health() -> "str":
        return "ok"

    parent.mount(
        child,
        namespace="billing",
        transforms=[
            ToolTransform(
                "create_charge",
                name="charge",
                arg_renames={"customer_id": "account"},
                hidden_args={"env": "live"},
            )
        ],
    )
    parent.add_transform(Visibility.deny(tags=["internal"]))

    async with (
        AsyncTestClient(app=parent.app),
        MCPStreamableHTTPClient(
            "http://testserver/mcp",
            transport=ASGIStreamingTransport(parent.app),
            protocol_version=protocol_version,
        ) as mcp_client,
    ):
        await mcp_client.initialize()
        if protocol_version == "2025-11-25":
            assert mcp_client.session_id is not None
        else:
            assert mcp_client.session_id is None

        tools = await mcp_client.list_tools()
        tool_by_name = {entry["name"]: entry for entry in tools}
        assert set(tool_by_name) == {"health", "billing_charge"}
        charge_props = tool_by_name["billing_charge"]["inputSchema"]["properties"]
        assert "account" in charge_props
        assert "customer_id" not in charge_props
        assert "env" not in charge_props

        charge_raw = await mcp_client.call_tool("billing_charge", {"account": "acct-7", "cents": 450})
        charge_data = from_json(charge_raw) if isinstance(charge_raw, str) else charge_raw
        assert charge_data == {"customer": "acct-7", "cents": 450, "env": "live"}

        with pytest.raises(MCPClientError) as internal_err:
            await mcp_client.call_tool("billing_ledger_reset", {})
        assert internal_err.value.code == INVALID_PARAMS

        with pytest.raises(MCPClientError) as hidden_arg_err:
            await mcp_client.call_tool("billing_charge", {"account": "acct-7", "cents": 450, "env": "override"})
        assert hidden_arg_err.value.code == INVALID_PARAMS

        resources = await mcp_client.request("resources/list", {})
        resource_uris = [r["uri"] for r in resources["resources"]]
        assert "invoice://billing/summary" in resource_uris
        assert "invoice://summary" not in resource_uris

        templates = await mcp_client.request("resources/templates/list", {})
        assert [t["uriTemplate"] for t in templates["resourceTemplates"]] == ["invoice://billing/items/{item_id}"]

        summary_read = await mcp_client.request("resources/read", {"uri": "invoice://billing/summary"})
        assert summary_read["contents"][0]["text"] == "total:450"

        item_read = await mcp_client.request("resources/read", {"uri": "invoice://billing/items/inv-9"})
        assert item_read["contents"][0]["text"] == "line:inv-9"

        prompts = await mcp_client.request("prompts/list", {})
        assert [p["name"] for p in prompts["prompts"]] == ["billing_receipt"]

        prompt_out = await mcp_client.request(
            "prompts/get", {"name": "billing_receipt", "arguments": {"invoice_id": "99"}}
        )
        assert prompt_out["messages"][0]["content"]["text"] == "Receipt for 99"


@pytest.mark.asyncio
async def test_as_proxy_end_to_end_over_streamable_http() -> "None":
    """Verify `MCP.as_proxy` live in-process proxying via `ASGIStreamingTransport` and fail-closed headers."""
    with pytest.raises(URLPolicyError):
        MCP.as_proxy("http://169.254.169.254/mcp")

    upstream = MCP("upstream-srv", logging_config=None)

    @upstream.tool("inspect_caller")
    def inspect_caller(query: "str", mcp_context: MCPRequestContext) -> "dict[str, Any]":
        req = mcp_context.request
        assert req is not None
        return {
            "query": query,
            "tenant": req.headers.get("x-tenant-id"),
            "secret": req.headers.get("x-secret"),
        }

    @upstream.resource("upstream://status", name="status")
    def upstream_status() -> "str":
        return "upstream-ready"

    @upstream.prompt("help_prompt")
    def help_prompt(topic: "str") -> "str":
        return f"Help on {topic}"

    proxy = MCP.as_proxy(
        "https://upstream.example/mcp",
        name="edge-proxy",
        namespace="up",
        allowed_hosts=["upstream.example"],
        header_policy=HeaderForwardingPolicy(allowed_headers=("x-tenant-id",)),
        transport=ASGIStreamingTransport(upstream.app),
        logging_config=None,
    )

    async with AsyncTestClient(app=upstream.app), AsyncTestClient(app=proxy.app) as client:
        listed = (await _post_modern_async(client, "tools/list")).json()
        assert [entry["name"] for entry in listed["result"]["tools"]] == ["up_inspect_caller"]

        call_resp = await _post_modern_async(
            client,
            "tools/call",
            {"name": "up_inspect_caller", "arguments": {"query": "ping"}},
            headers={"X-Tenant-Id": "acme", "X-Secret": _PLACEHOLDER_TOKEN},
        )
        assert call_resp.status_code == 200
        assert from_json(call_resp.json()["result"]["content"][0]["text"]) == {
            "query": "ping",
            "tenant": "acme",
            "secret": None,
        }

        res_list = (await _post_modern_async(client, "resources/list")).json()
        proxied_uris = [r["uri"] for r in res_list["result"]["resources"]]
        assert "upstream://up/status" in proxied_uris
        assert "upstream://status" not in proxied_uris

        res_read = (await _post_modern_async(client, "resources/read", {"uri": "upstream://up/status"})).json()
        assert res_read["result"]["contents"][0]["text"] == "upstream-ready"

        prompt_list = (await _post_modern_async(client, "prompts/list")).json()
        assert [p["name"] for p in prompt_list["result"]["prompts"]] == ["up_help_prompt"]

        prompt_get = (
            await _post_modern_async(
                client,
                "prompts/get",
                {"name": "up_help_prompt", "arguments": {"topic": "proxy"}},
            )
        ).json()
        assert prompt_get["result"]["messages"][0]["content"]["text"] == "Help on proxy"


@pytest.mark.asyncio
async def test_from_openapi_end_to_end_get_and_post_over_streamable_http() -> "None":
    """Verify `MCP.from_openapi` executes OpenAPI 3.1 `GET` and `POST` tools via `httpx2.MockTransport`."""
    spec: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "Orders API", "version": "1.0.0"},
        "servers": [{"url": "https://orders.example.com"}],
        "components": {
            "schemas": {
                "NewOrder": {
                    "type": "object",
                    "required": ["sku", "qty"],
                    "properties": {
                        "sku": {"type": "string"},
                        "qty": {"type": "integer"},
                    },
                }
            }
        },
        "paths": {
            "/orders/{order_id}": {
                "get": {
                    "operationId": "get_order",
                    "summary": "Fetch an order by ID",
                    "parameters": [
                        {"name": "order_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "expand", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Order record"}},
                }
            },
            "/orders": {
                "post": {
                    "operationId": "create_order",
                    "summary": "Create a new order",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/NewOrder"},
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                }
            },
        },
    }

    seen_requests: list[tuple[str, str, str | None]] = []

    def _mock_handler(request: "httpx2.Request") -> "httpx2.Response":
        seen_requests.append((request.method, str(request.url), request.headers.get("authorization")))
        if request.method == "GET":
            assert str(request.url) == "https://orders.example.com/orders/ord%2F42?expand=items"
            return httpx2.Response(200, json={"order_id": "ord/42", "expand": "items", "status": "shipped"})
        if request.method == "POST":
            assert str(request.url) == "https://orders.example.com/orders"
            body_obj = decode_json(request.content)
            assert body_obj == {"sku": "widget-1", "qty": 3}
            return httpx2.Response(201, json={"order_id": "ord-99", "sku": "widget-1", "qty": 3})
        return httpx2.Response(405, json={"error": "method not allowed"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_mock_handler)) as mock_client:
        server = MCP.from_openapi(
            spec,
            allowed_hosts=["orders.example.com"],
            headers={"Authorization": f"Bearer {_PLACEHOLDER_TOKEN}"},
            client=mock_client,
            logging_config=None,
        )
        async with AsyncTestClient(app=server.app) as client:
            listed = (await _post_modern_async(client, "tools/list")).json()
            tools_by_name = {tool["name"]: tool for tool in listed["result"]["tools"]}
            assert set(tools_by_name) == {"create_order", "get_order"}
            assert tools_by_name["get_order"]["annotations"]["readOnlyHint"] is True
            assert tools_by_name["create_order"]["annotations"]["readOnlyHint"] is False

            get_resp = await _post_modern_async(
                client,
                "tools/call",
                {"name": "get_order", "arguments": {"order_id": "ord/42", "expand": "items"}},
            )
            assert get_resp.status_code == 200
            get_result = get_resp.json()["result"]
            assert get_result["isError"] is False
            assert get_result["structuredContent"] == {"order_id": "ord/42", "expand": "items", "status": "shipped"}

            post_resp = await _post_modern_async(
                client,
                "tools/call",
                {"name": "create_order", "arguments": {"body": {"sku": "widget-1", "qty": 3}}},
            )
            assert post_resp.status_code == 200
            post_result = post_resp.json()["result"]
            assert post_result["isError"] is False
            assert post_result["structuredContent"] == {"order_id": "ord-99", "sku": "widget-1", "qty": 3}

            missing_body_resp = await _post_modern_async(
                client,
                "tools/call",
                {"name": "create_order", "arguments": {}},
            )
            assert missing_body_resp.status_code == 400
            assert missing_body_resp.json()["error"]["code"] == INVALID_PARAMS

    assert seen_requests == [
        ("GET", "https://orders.example.com/orders/ord%2F42?expand=items", f"Bearer {_PLACEHOLDER_TOKEN}"),
        ("POST", "https://orders.example.com/orders", f"Bearer {_PLACEHOLDER_TOKEN}"),
    ]


def test_elicit_and_multi_round_resolve_preserve_responses_under_request_state() -> "None":
    """Verify answered `Elicit` responses survive subsequent `Resolve` rounds under `tool_request_state`."""

    async def multi_round_resolver(
        context: "MCPRequestContext",
        input_responses: "dict[str, Any] | None" = None,
    ) -> "MCPInputRequiredResult | str":
        if context.request_state is None:
            return MCPInputRequiredResult(
                input_requests={
                    "step_one": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "Step 1",
                            "requestedSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
                        },
                    }
                },
                request_state="round-1",
            )
        if context.request_state == "round-1":
            return MCPInputRequiredResult(
                input_requests={
                    "step_two": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "Step 2",
                            "requestedSchema": {"type": "object", "properties": {"b": {"type": "string"}}},
                        },
                    }
                },
                request_state="round-2",
            )
        assert input_responses is not None
        return f"{input_responses['step_one']['content']['a']}:{input_responses['step_two']['content']['b']}"

    server = MCP(
        "mrtr-elicit-resolve",
        config=MCPConfig(
            tool_request_state=MCPRequestStateConfig(
                secret=b"test-token-placeholder-secret-32b",
                owner_key=lambda ctx: ctx.client_id,
            )
        ),
        logging_config=None,
    )

    @server.tool("ship")
    def ship(
        confirm: Annotated[bool, Elicit("Confirm deploy?")],
        ticket: Annotated[str, Resolve(multi_round_resolver)],
    ) -> dict[str, Any]:
        return {"confirm": confirm, "ticket": ticket}

    caps_meta: dict[str, Any] = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
    with TestClient(app=server.app) as client:
        r1 = _post_modern(
            client,
            "tools/call",
            {"name": "ship", "arguments": {}, "_meta": caps_meta},
            msg_id=1,
        ).json()["result"]
        assert r1["resultType"] == "input_required"
        assert set(r1["inputRequests"]) == {"confirm", "step_one"}

        r2 = _post_modern(
            client,
            "tools/call",
            {
                "name": "ship",
                "arguments": {},
                "requestState": r1["requestState"],
                "inputResponses": {
                    "confirm": {"action": "accept", "content": {"confirm": True}},
                    "step_one": {"action": "accept", "content": {"a": "alpha"}},
                },
                "_meta": caps_meta,
            },
            msg_id=2,
        ).json()["result"]
        assert r2["resultType"] == "input_required"
        assert set(r2["inputRequests"]) == {"step_two"}

        r3 = _post_modern(
            client,
            "tools/call",
            {
                "name": "ship",
                "arguments": {},
                "requestState": r2["requestState"],
                "inputResponses": {
                    "step_two": {"action": "accept", "content": {"b": "beta"}},
                },
                "_meta": caps_meta,
            },
            msg_id=3,
        ).json()["result"]
        assert r3["resultType"] == "complete"
        assert from_json(r3["content"][0]["text"]) == {"confirm": True, "ticket": "alpha:beta"}

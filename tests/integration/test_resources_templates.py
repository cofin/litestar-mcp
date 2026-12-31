"""MCP 2026-07-28 resource-templates + completion/complete flows.

Ch4 of ``v0.5.0-consumer-readiness`` adds RFC 6570 Level 1 URI templates to
``@mcp_resource`` + ``mcp_resource_template`` opt-key, plus the
``resources/templates/list`` and ``completion/complete`` JSON-RPC methods.
"""

from typing import Any

import pytest
from litestar import Litestar, get
from litestar.params import FromPath
from litestar.testing import AsyncTestClient

from litestar_mcp import LitestarMCP, MCPConfig, mcp_resource

pytestmark = pytest.mark.integration


@pytest.fixture
def anyio_backend() -> "str":
    return "asyncio"


def _app(*handlers: "Any") -> "Litestar":
    return Litestar(route_handlers=list(handlers), plugins=[LitestarMCP(MCPConfig())])


async def _rpc(
    client: "AsyncTestClient[Any]", method: "str", params: "dict[str, Any] | None" = None
) -> "dict[str, Any]":
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return (await client.post("/mcp", json=body)).json()  # type: ignore[no-any-return]


@pytest.mark.anyio
async def test_resources_templates_list_surfaces_registered_template() -> "None":
    @get(
        "/wf/{wid:str}/{fid:str}",
        mcp_resource="wf",
        mcp_resource_template="app://w/{wid}/f/{fid}",
        sync_to_thread=False,
    )
    def handler(wid: FromPath[str], fid: FromPath[str]) -> "dict[str, str]":
        return {"wid": wid, "fid": fid}

    async with AsyncTestClient(app=_app(handler)) as client:
        resp = await _rpc(client, "resources/templates/list")
        templates = resp["result"]["resourceTemplates"]
        assert any(t["uriTemplate"] == "app://w/{wid}/f/{fid}" and t["name"] == "wf" for t in templates)


@pytest.mark.anyio
async def test_resources_read_dispatches_template_uri_with_extracted_vars() -> "None":
    @get(
        "/wf/{wid:str}/{fid:str}",
        mcp_resource="wf",
        mcp_resource_template="app://w/{wid}/f/{fid}",
        sync_to_thread=False,
    )
    def handler(wid: FromPath[str], fid: FromPath[str]) -> "dict[str, str]":
        return {"wid": wid, "fid": fid}

    async with AsyncTestClient(app=_app(handler)) as client:
        resp = await _rpc(client, "resources/read", {"uri": "app://w/42/f/99"})
        content = resp["result"]["contents"][0]["text"]
        assert '"wid":"42"' in content or '"wid": "42"' in content
        assert '"fid":"99"' in content or '"fid": "99"' in content


@pytest.mark.anyio
async def test_resources_read_unknown_uri_returns_error() -> "None":
    @get(
        "/wf/{wid:str}",
        mcp_resource="wf",
        mcp_resource_template="app://w/{wid}",
        sync_to_thread=False,
    )
    def handler(wid: FromPath[str]) -> "dict[str, str]":
        return {"wid": wid}

    async with AsyncTestClient(app=_app(handler)) as client:
        resp = await _rpc(client, "resources/read", {"uri": "unknown://x"})
        assert "error" in resp


@pytest.mark.anyio
async def test_completion_complete_returns_empty_default_for_registered_template() -> "None":
    @get(
        "/wf/{wid:str}",
        mcp_resource="wf",
        mcp_resource_template="app://w/{wid}",
        sync_to_thread=False,
    )
    def handler(wid: FromPath[str]) -> "dict[str, str]":
        return {"wid": wid}

    async with AsyncTestClient(app=_app(handler)) as client:
        resp = await _rpc(
            client,
            "completion/complete",
            {"ref": {"type": "ref/resource", "uri": "app://w/{wid}"}, "argument": {"name": "wid", "value": "ab"}},
        )
        assert resp["result"]["completion"] == {"values": [], "total": 0, "hasMore": False}


@pytest.mark.anyio
async def test_completion_complete_returns_empty_for_unknown_ref() -> "None":
    async with AsyncTestClient(app=_app()) as client:
        resp = await _rpc(
            client,
            "completion/complete",
            {"ref": {"type": "ref/resource", "uri": "app://unknown"}, "argument": {"name": "x", "value": ""}},
        )
        assert resp["result"]["completion"] == {"values": [], "total": 0, "hasMore": False}


@pytest.mark.anyio
async def test_concrete_resource_still_resolves_via_litestar_scheme() -> "None":
    """Template registration does not break the existing ``litestar://<name>`` path."""

    @get("/config", mcp_resource="app_config", sync_to_thread=False)
    def handler() -> "dict[str, bool]":
        return {"debug": True}

    async with AsyncTestClient(app=_app(handler)) as client:
        resp = await _rpc(client, "resources/read", {"uri": "litestar://app_config"})
        assert resp["result"]["contents"][0]["text"] in ('{"debug":true}', '{"debug": true}')


@pytest.mark.anyio
async def test_ambiguous_templates_resolve_first_registered() -> "None":
    """When two templates could match the same URI, registration order wins."""

    @get("/a/{x:str}", mcp_resource="first", mcp_resource_template="app://x/{x}", sync_to_thread=False)
    def first(x: FromPath[str]) -> "dict[str, str]":
        return {"which": "first", "x": x}

    @get("/b/{x:str}", mcp_resource="second", mcp_resource_template="app://x/{x}", sync_to_thread=False)
    def second(x: FromPath[str]) -> "dict[str, str]":
        return {"which": "second", "x": x}

    async with AsyncTestClient(app=_app(first, second)) as client:
        resp = await _rpc(client, "resources/read", {"uri": "app://x/42"})
        assert '"which":"first"' in resp["result"]["contents"][0]["text"].replace(" ", "")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "res_name", "expected_template", "read_uri", "expected_id"),
    [
        ("opt_template", "wf", "app://w/{wid}", "app://w/7", "7"),
        ("opt_uri_with_var", "x_res", "app://x/{wid}", "app://x/7", "7"),
        ("decorator_uri_outer", "dec_tpl", "app://dec/{wid}", "app://dec/42", "42"),
        ("decorator_uri_template_inner", "exp_tpl", "app://exp/{wid}", "app://exp/42", "42"),
    ],
)
async def test_templated_routes_excluded_from_resources_list_across_registration_forms(
    mode: "str",
    res_name: "str",
    expected_template: "str",
    read_uri: "str",
    expected_id: "str",
) -> "None":
    if mode == "opt_template":

        @get(
            "/r/{wid:str}",
            mcp_resource=res_name,
            mcp_resource_template=expected_template,
            sync_to_thread=False,
        )
        def opt_tpl_handler(wid: FromPath[str]) -> "dict[str, str]":
            return {"wid": wid}

        target_handler: Any = opt_tpl_handler
    elif mode == "opt_uri_with_var":

        @get(
            "/r/{wid:str}",
            mcp_resource=res_name,
            mcp_resource_uri=expected_template,
            sync_to_thread=False,
        )
        def opt_uri_handler(wid: FromPath[str]) -> "dict[str, str]":
            return {"wid": wid}

        target_handler = opt_uri_handler
    elif mode == "decorator_uri_outer":

        @mcp_resource(res_name, uri=expected_template)
        @get("/r/{wid:str}", sync_to_thread=False)
        def dec_outer_handler(wid: FromPath[str]) -> "dict[str, str]":
            return {"wid": wid}

        target_handler = dec_outer_handler
    else:

        @get("/r/{wid:str}", sync_to_thread=False)
        @mcp_resource(res_name, uri_template=expected_template)
        def dec_inner_handler(wid: FromPath[str]) -> "dict[str, str]":
            return {"wid": wid}

        target_handler = dec_inner_handler

    async with AsyncTestClient(app=_app(target_handler)) as client:
        listed = await _rpc(client, "resources/list")
        templates_resp = await _rpc(client, "resources/templates/list")
        read_ok = await _rpc(client, "resources/read", {"uri": read_uri})
        read_litestar = await _rpc(client, "resources/read", {"uri": f"litestar://{res_name}"})
        complete_resp = await _rpc(
            client,
            "completion/complete",
            {"ref": {"type": "ref/resource", "uri": expected_template}, "argument": {"name": "wid", "value": ""}},
        )

    resources = listed["result"]["resources"]
    assert all(r["name"] != res_name for r in resources)
    assert all(r["uri"] not in {f"litestar://{res_name}", expected_template} for r in resources)

    templates = templates_resp["result"]["resourceTemplates"]
    assert any(t["name"] == res_name and t["uriTemplate"] == expected_template for t in templates)

    text = read_ok["result"]["contents"][0]["text"].replace(" ", "")
    assert f'"wid":"{expected_id}"' in text
    assert "error" in read_litestar
    assert complete_resp["result"]["completion"] == {"values": [], "total": 0, "hasMore": False}

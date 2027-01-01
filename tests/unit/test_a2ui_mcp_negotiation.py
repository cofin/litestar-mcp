"""Unit tests for A2UI v1.0 MCP capability negotiation, `rendererDataModel`, and `a2ui://` resources."""

from typing import Any

import pytest
from litestar import Litestar, get
from litestar.di import NamedDependency
from litestar.params import FromPath
from litestar.testing import AsyncTestClient

from litestar_mcp import MCP, LitestarMCP, MCPConfig, mcp_resource
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.config import (
    A2UI_EXTENSION,
    A2UI_MIME_TYPE,
    UI_EXTENSION,
    UI_MIME_TYPE,
    A2UIConfig,
)
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_MCP_CATALOG_ID,
    A2UI_PROTOCOL_VERSION,
    A2UI_RENDERER_DATA_MODEL_META_KEY,
    A2UICreateSurface,
    A2UIMessage,
    a2ui_reserved_tool_meta,
    a2ui_tool_meta,
    encode_a2ui_messages,
)
from tests.unit.conftest import mcp_post_async

SAMPLE_MESSAGES = [
    A2UIMessage(
        create_surface=A2UICreateSurface(
            surface_id="main-surface",
            catalog_id=A2UI_BASIC_CATALOG_ID,
            components=[{"id": "root", "component": "Text", "text": "Hello"}],
            data_model={"greeting": "hi"},
        )
    )
]
SAMPLE_RAW_MESSAGES: list[dict[str, Any]] = [
    {
        "version": A2UI_PROTOCOL_VERSION,
        "createSurface": {
            "surfaceId": "main-surface",
            "catalogId": A2UI_BASIC_CATALOG_ID,
            "components": [{"id": "root", "component": "Text", "text": "Hello"}],
            "dataModel": {"greeting": "hi"},
            "sendDataModel": False,
        },
    }
]


async def _init_2025_session(
    client: AsyncTestClient[Any],
    *,
    capabilities: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": capabilities or {},
                "clientInfo": {"name": "a2ui-client", "version": "1.0.0"},
            },
        },
    )
    assert resp.status_code == 200
    session_id = resp.headers["mcp-session-id"]
    return session_id, resp.json()["result"]


def _cap_app_plain() -> Litestar:
    @get("/ping-tool", mcp_tool="ping_tool", sync_to_thread=False)
    def ping_tool() -> dict[str, str]:
        return {"status": "ok"}

    return Litestar(route_handlers=[ping_tool], plugins=[LitestarMCP()])


def _cap_app_pure_a2ui_resource() -> Litestar:
    @get("/surface", mcp_resource="surface_res", mcp_resource_uri="a2ui://surface/main", sync_to_thread=False)
    def surface_res() -> list[dict[str, Any]]:
        return SAMPLE_RAW_MESSAGES

    return Litestar(route_handlers=[surface_res], plugins=[LitestarMCP()])


def _cap_app_pure_a2ui_template() -> Litestar:
    @get(
        "/surface/{surface_id:str}",
        mcp_resource="surface_tpl",
        mcp_resource_template="a2ui://surface/{surface_id}",
        sync_to_thread=False,
    )
    def surface_tpl(surface_id: FromPath[str]) -> str:
        return encode_a2ui_messages(SAMPLE_MESSAGES).decode("utf-8")

    return Litestar(route_handlers=[surface_tpl], plugins=[LitestarMCP()])


def _cap_app_pure_a2ui_tool() -> Litestar:
    @get(
        "/tool",
        mcp_tool="a2ui_widget",
        mcp_tool_meta=a2ui_tool_meta(resource_uri="a2ui://surface/main"),
        sync_to_thread=False,
    )
    def a2ui_widget() -> dict[str, str]:
        return {"status": "ok"}

    return Litestar(route_handlers=[a2ui_widget], plugins=[LitestarMCP()])


def _cap_app_reserved_tool_only() -> Litestar:
    @get(
        "/a2ui-action",
        mcp_tool="a2ui_action",
        mcp_tool_meta=a2ui_reserved_tool_meta(),
        sync_to_thread=False,
    )
    def reserved_action() -> dict[str, str]:
        return {"status": "ok"}

    return Litestar(route_handlers=[reserved_action], plugins=[LitestarMCP()])


def _cap_app_dual() -> Litestar:
    @get("/a2ui-surface", mcp_resource="a2ui_surface", mcp_resource_uri="a2ui://surface/main", sync_to_thread=False)
    def a2ui_surface() -> list[dict[str, Any]]:
        return SAMPLE_RAW_MESSAGES

    @get(
        "/ui-app",
        mcp_resource="ui_app",
        mcp_resource_uri="ui://panel/main.html",
        mcp_resource_mime_type=UI_MIME_TYPE,
        sync_to_thread=False,
    )
    def ui_app() -> str:
        return "<!doctype html><html><body>Panel</body></html>"

    return Litestar(route_handlers=[a2ui_surface, ui_app], plugins=[LitestarMCP()])


def _cap_app_suppressed() -> Litestar:
    @get(
        "/surface-suppressed",
        mcp_resource="surface_suppressed",
        mcp_resource_uri="a2ui://surface/main",
        sync_to_thread=False,
    )
    def surface_suppressed() -> list[dict[str, Any]]:
        return SAMPLE_RAW_MESSAGES

    return Litestar(route_handlers=[surface_suppressed], plugins=[LitestarMCP(MCPConfig(a2ui=False))])


def _cap_app_custom() -> Litestar:
    custom_cfg = A2UIConfig(
        enabled=True,
        supported_catalog_ids=("custom:cat",),
        accepts_inline_catalogs=True,
        supported_versions=("1.0",),
    )

    @get("/plain", mcp_tool="plain_tool", sync_to_thread=False)
    def plain_tool() -> dict[str, str]:
        return {"status": "ok"}

    return Litestar(route_handlers=[plain_tool], plugins=[LitestarMCP(MCPConfig(a2ui=custom_cfg))])


_CAPABILITY_BUILDERS = {
    "plain": _cap_app_plain,
    "pure_a2ui_resource": _cap_app_pure_a2ui_resource,
    "pure_a2ui_template": _cap_app_pure_a2ui_template,
    "pure_a2ui_tool": _cap_app_pure_a2ui_tool,
    "reserved_tool_only": _cap_app_reserved_tool_only,
    "dual_a2ui_and_sep1865": _cap_app_dual,
    "suppressed_a2ui": _cap_app_suppressed,
    "custom_config": _cap_app_custom,
}


def _build_capability_app(scenario: str) -> Litestar:
    return _CAPABILITY_BUILDERS[scenario]()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_a2ui", "expected_sep1865"),
    [
        ("plain", None, None),
        (
            "pure_a2ui_resource",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                    "acceptsInlineCatalogs": False,
                    "supportedVersions": [A2UI_PROTOCOL_VERSION],
                },
                "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                "acceptsInlineCatalogs": False,
            },
            None,
        ),
        (
            "pure_a2ui_template",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                    "acceptsInlineCatalogs": False,
                    "supportedVersions": [A2UI_PROTOCOL_VERSION],
                },
                "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                "acceptsInlineCatalogs": False,
            },
            None,
        ),
        (
            "pure_a2ui_tool",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                    "acceptsInlineCatalogs": False,
                    "supportedVersions": [A2UI_PROTOCOL_VERSION],
                },
                "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                "acceptsInlineCatalogs": False,
            },
            None,
        ),
        (
            "reserved_tool_only",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                    "acceptsInlineCatalogs": False,
                    "supportedVersions": [A2UI_PROTOCOL_VERSION],
                },
                "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                "acceptsInlineCatalogs": False,
            },
            None,
        ),
        (
            "dual_a2ui_and_sep1865",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                    "acceptsInlineCatalogs": False,
                    "supportedVersions": [A2UI_PROTOCOL_VERSION],
                },
                "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
                "acceptsInlineCatalogs": False,
            },
            {"mimeTypes": [UI_MIME_TYPE]},
        ),
        ("suppressed_a2ui", None, None),
        (
            "custom_config",
            {
                "agentCapabilities": {
                    "supportedCatalogIds": ["custom:cat"],
                    "acceptsInlineCatalogs": True,
                    "supportedVersions": ["1.0"],
                },
                "supportedCatalogIds": ["custom:cat"],
                "acceptsInlineCatalogs": True,
            },
            None,
        ),
    ],
    ids=[
        "plain_app",
        "pure_a2ui_resource",
        "pure_a2ui_template",
        "pure_a2ui_tool",
        "reserved_tool_only_no_sep1865_bleed",
        "dual_a2ui_and_sep1865",
        "suppressed_a2ui",
        "custom_a2ui_config",
    ],
)
async def test_a2ui_capability_advertisement_matrix(
    scenario: str,
    expected_a2ui: dict[str, Any] | None,
    expected_sep1865: dict[str, Any] | None,
) -> None:
    """Advertise `org.a2ui/ui` `agentCapabilities` across `server/discover` and `initialize` without SEP-1865 bleed."""
    app = _build_capability_app(scenario)
    async with AsyncTestClient(app=app) as client:
        discover_resp = await mcp_post_async(client, "server/discover")
        assert discover_resp.status_code == 200
        discover_extensions = discover_resp.json()["result"]["capabilities"].get("extensions", {})

        session_id, init_result = await _init_2025_session(client)
        init_extensions = init_result["capabilities"].get("extensions", {})
        await client.delete("/mcp", headers={"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": session_id})

    assert discover_extensions.get(A2UI_EXTENSION) == expected_a2ui
    assert discover_extensions.get(UI_EXTENSION) == expected_sep1865
    assert init_extensions.get(A2UI_EXTENSION) == expected_a2ui
    assert init_extensions.get(UI_EXTENSION) == expected_sep1865


@pytest.mark.asyncio
async def test_a2ui_config_reserved_handler_triggers_capability_without_routes() -> None:
    """Advertise `org.a2ui/ui` when `A2UIConfig` configures a reserved handler even without `a2ui://` routes."""

    def _handle_action(args: dict[str, Any], ctx: Any) -> dict[str, str]:
        return {"ok": "1"}

    cfg = MCPConfig(a2ui=A2UIConfig(action_handler=_handle_action))
    app = Litestar(route_handlers=[], plugins=[LitestarMCP(cfg)])
    async with AsyncTestClient(app=app) as client:
        discover_resp = await mcp_post_async(client, "server/discover")
        assert discover_resp.status_code == 200
        extensions = discover_resp.json()["result"]["capabilities"].get("extensions", {})
        assert A2UI_EXTENSION in extensions
        assert UI_EXTENSION not in extensions


@pytest.mark.asyncio
async def test_reserved_tool_with_explicit_ui_resource_uri_still_advertises_sep1865() -> None:
    """Keep SEP-1865 advertisement active if a reserved `a2ui_*` tool explicitly defines `_meta.ui.resourceUri`."""

    @get(
        "/a2ui-action",
        mcp_tool="a2ui_action",
        mcp_tool_meta={
            A2UI_EXTENSION: {"visibility": ["app"]},
            "ui": {"visibility": ["app"], "resourceUri": "ui://panel/action.html"},
        },
        sync_to_thread=False,
    )
    def action_tool() -> dict[str, str]:
        return {"status": "ok"}

    app = Litestar(route_handlers=[action_tool], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        discover_resp = await mcp_post_async(client, "server/discover")
        extensions = discover_resp.json()["result"]["capabilities"]["extensions"]
        assert A2UI_EXTENSION in extensions
        assert extensions[UI_EXTENSION] == {"mimeTypes": [UI_MIME_TYPE]}


def _build_standalone_a2ui_app(mode: str, read_uri: str, config: MCPConfig) -> Litestar:
    expected_bytes = encode_a2ui_messages(SAMPLE_MESSAGES)
    expected_text = expected_bytes.decode("utf-8")
    mcp = MCP(name="a2ui-standalone", config=config)
    if mode == "standalone_static_str":

        @mcp.resource(read_uri, sync_to_thread=False)
        def standalone_str() -> str:
            return expected_text

    elif mode == "standalone_static_bytes":

        @mcp.resource(read_uri, sync_to_thread=False)
        def standalone_bytes() -> bytes:
            return expected_bytes

    elif mode == "standalone_static_list_struct":

        @mcp.resource(read_uri, sync_to_thread=False)
        def standalone_structs() -> list[A2UIMessage]:
            return SAMPLE_MESSAGES

    else:

        @mcp.resource("a2ui://standalone/tpl/{surface_id}", sync_to_thread=False)
        def standalone_tpl(surface_id: str) -> list[dict[str, Any]]:
            assert surface_id == "overview"
            return SAMPLE_RAW_MESSAGES

    return mcp.app


def _build_route_a2ui_app(mode: str, read_uri: str, config: MCPConfig) -> Litestar:
    expected_bytes = encode_a2ui_messages(SAMPLE_MESSAGES)
    expected_text = expected_bytes.decode("utf-8")
    handler: Any
    if mode == "route_static_str":

        @get("/s", mcp_resource="s", mcp_resource_uri=read_uri, sync_to_thread=False)
        def _h_str() -> str:
            return expected_text

        handler = _h_str
    elif mode == "route_static_bytes":

        @get("/b", mcp_resource="b", mcp_resource_uri=read_uri, sync_to_thread=False)
        def _h_bytes() -> bytes:
            return expected_bytes

        handler = _h_bytes
    elif mode == "route_static_octet_stream_bytes":

        @get(
            "/ob",
            mcp_resource="ob",
            mcp_resource_uri=read_uri,
            media_type="application/octet-stream",
            sync_to_thread=False,
        )
        def _h_octet() -> bytes:
            return expected_bytes

        handler = _h_octet
    elif mode == "route_static_list_dict":

        @get("/ld", mcp_resource="ld", mcp_resource_uri=read_uri, sync_to_thread=False)
        def _h_dicts() -> list[dict[str, Any]]:
            return SAMPLE_RAW_MESSAGES

        handler = _h_dicts
    elif mode == "route_static_list_struct":

        @get("/ls", mcp_resource="ls", mcp_resource_uri=read_uri, sync_to_thread=False)
        def _h_structs() -> list[A2UIMessage]:
            return SAMPLE_MESSAGES

        handler = _h_structs
    elif mode == "decorator_static":

        @mcp_resource("dec", uri=read_uri)
        @get("/dec", sync_to_thread=False)
        def _h_dec() -> bytes:
            return expected_bytes

        handler = _h_dec
    else:

        @get(
            "/tpl/{surface_id:str}",
            mcp_resource="tpl",
            mcp_resource_template="a2ui://surface/tpl/{surface_id}",
            sync_to_thread=False,
        )
        def _h_tpl(surface_id: FromPath[str]) -> bytes:
            assert surface_id == "dashboard"
            return expected_bytes

        handler = _h_tpl
    return Litestar(route_handlers=[handler], plugins=[LitestarMCP(config)])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "read_uri"),
    [
        ("route_static_str", "a2ui://surface/str"),
        ("route_static_bytes", "a2ui://surface/bytes"),
        ("route_static_octet_stream_bytes", "a2ui://surface/octet-bytes"),
        ("route_static_list_dict", "a2ui://surface/dicts"),
        ("route_static_list_struct", "a2ui://surface/structs"),
        ("decorator_static", "a2ui://surface/dec"),
        ("route_template", "a2ui://surface/tpl/dashboard"),
        ("standalone_static_str", "a2ui://standalone/str"),
        ("standalone_static_bytes", "a2ui://standalone/bytes"),
        ("standalone_static_list_struct", "a2ui://standalone/structs"),
        ("standalone_template", "a2ui://standalone/tpl/overview"),
    ],
    ids=[
        "route_static_str",
        "route_static_bytes",
        "route_static_octet_stream_bytes",
        "route_static_list_dict",
        "route_static_list_struct",
        "decorator_static",
        "route_template",
        "standalone_static_str",
        "standalone_static_bytes",
        "standalone_static_list_struct",
        "standalone_template",
    ],
)
async def test_a2ui_resource_mime_text_and_cache_headers(mode: str, read_uri: str) -> None:
    """Default `a2ui://` resources to `application/a2ui+json` UTF-8 text and emit cache metadata on `2026-07-28`."""
    config = MCPConfig(cache_ttl_ms=15_000, cache_scope="public")
    is_template = "template" in mode
    app = (
        _build_standalone_a2ui_app(mode, read_uri, config)
        if mode.startswith("standalone_")
        else _build_route_a2ui_app(mode, read_uri, config)
    )

    async with AsyncTestClient(app=app) as client:
        if is_template:
            tpl_resp = await mcp_post_async(client, "resources/templates/list")
            assert tpl_resp.status_code == 200
            templates = tpl_resp.json()["result"]["resourceTemplates"]
            assert len(templates) == 1
            assert templates[0]["mimeType"] == A2UI_MIME_TYPE
        else:
            list_resp = await mcp_post_async(client, "resources/list")
            assert list_resp.status_code == 200
            resources = list_resp.json()["result"]["resources"]
            entry = next(item for item in resources if item["uri"] == read_uri)
            assert entry["mimeType"] == A2UI_MIME_TYPE

        read_resp = await mcp_post_async(client, "resources/read", {"uri": read_uri})
        assert read_resp.status_code == 200
        result = read_resp.json()["result"]

    assert result["ttlMs"] == 15_000
    assert result["cacheScope"] == "public"
    contents = result["contents"]
    assert len(contents) == 1
    assert contents[0]["uri"] == read_uri
    assert contents[0]["mimeType"] == A2UI_MIME_TYPE
    assert "blob" not in contents[0]
    assert decode_json(contents[0]["text"]) == decode_json(encode_json(SAMPLE_MESSAGES))


@pytest.mark.asyncio
async def test_a2ui_resource_explicit_mime_override_is_preserved() -> None:
    """Explicit resource MIME metadata overrides the `a2ui://` default MIME type."""
    custom_mime = "application/vnd.a2ui.custom+json"

    @mcp_resource("custom_a2ui", uri="a2ui://surface/custom", mime_type=custom_mime)
    @get("/custom-a2ui", sync_to_thread=False)
    def custom_a2ui() -> list[dict[str, Any]]:
        return SAMPLE_RAW_MESSAGES

    app = Litestar(route_handlers=[custom_a2ui], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        list_resp = await mcp_post_async(client, "resources/list")
        read_resp = await mcp_post_async(client, "resources/read", {"uri": "a2ui://surface/custom"})

    entry = next(item for item in list_resp.json()["result"]["resources"] if item["uri"] == "a2ui://surface/custom")
    assert entry["mimeType"] == custom_mime
    assert read_resp.json()["result"]["contents"][0]["mimeType"] == custom_mime


@pytest.mark.asyncio
async def test_dual_era_a2ui_renderer_capabilities_precedence() -> None:
    """Resolve `MCPRequestContext.a2ui_capabilities` in strict 3-level spec precedence across both eras."""

    @get("/inspect-a2ui", mcp_tool="inspect_a2ui", mcp_output_schema=True, sync_to_thread=False)
    def inspect_a2ui(mcp_context: NamedDependency[MCPRequestContext]) -> dict[str, Any]:
        return {
            "caps": mcp_context.a2ui_capabilities if mcp_context is not None else None,
            "dataModel": mcp_context.a2ui_data_model if mcp_context is not None else None,
            "uiCaps": mcp_context.ui_capabilities if mcp_context is not None else None,
        }

    session_a2ui_caps = {"supportedCatalogIds": ["session:catalog"], "acceptsInlineCatalogs": False}
    session_sep_caps = {"mimeTypes": [UI_MIME_TYPE]}
    override_a2ui_caps = {"supportedCatalogIds": ["meta-a2ui:catalog"], "acceptsInlineCatalogs": True}
    modern_a2ui_caps = {"supportedCatalogIds": ["modern-2026:catalog"], "acceptsInlineCatalogs": False}

    app = Litestar(route_handlers=[inspect_a2ui], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        session_id, _ = await _init_2025_session(
            client,
            capabilities={
                "extensions": {
                    A2UI_EXTENSION: session_a2ui_caps,
                    UI_EXTENSION: session_sep_caps,
                }
            },
        )
        headers_2025 = {"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": session_id}

        baseline_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "inspect_a2ui", "arguments": {}},
            },
            headers=headers_2025,
        )
        assert baseline_resp.status_code == 200
        assert baseline_resp.json()["result"]["structuredContent"] == {
            "caps": session_a2ui_caps,
            "dataModel": None,
            "uiCaps": session_sep_caps,
        }

        override_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "inspect_a2ui",
                    "arguments": {},
                    "_meta": {"a2ui": {"rendererCapabilities": override_a2ui_caps}},
                },
            },
            headers=headers_2025,
        )
        assert override_resp.status_code == 200
        assert override_resp.json()["result"]["structuredContent"]["caps"] == override_a2ui_caps

        await client.delete("/mcp", headers=headers_2025)

        modern_resp = await mcp_post_async(
            client,
            "tools/call",
            {
                "name": "inspect_a2ui",
                "arguments": {},
                "_meta": {
                    "io.modelcontextprotocol/clientCapabilities": {
                        "extensions": {A2UI_EXTENSION: modern_a2ui_caps},
                    },
                    "a2ui": {"rendererCapabilities": override_a2ui_caps},
                },
            },
        )
        assert modern_resp.status_code == 200
        assert modern_resp.json()["result"]["structuredContent"]["caps"] == modern_a2ui_caps


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_payload", "expected_model"),
    [
        (
            {
                A2UI_RENDERER_DATA_MODEL_META_KEY: {"surfaceId": "s1", "count": 3},
                "a2ui": {"rendererDataModel": {"surfaceId": "s1", "count": 999}},
            },
            {"surfaceId": "s1", "count": 3},
        ),
        (
            {"a2ui": {"rendererDataModel": {"surfaceId": "s2", "items": ["a", "b"]}}},
            {"surfaceId": "s2", "items": ["a", "b"]},
        ),
        (
            {"a2ui": {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}},
            None,
        ),
    ],
    ids=["top_level_precedence", "nested_a2ui_fallback", "absent_data_model"],
)
async def test_a2ui_renderer_data_model_extraction_both_eras(
    meta_payload: dict[str, Any],
    expected_model: dict[str, Any] | None,
) -> None:
    """Extract `a2ui_data_model` on both `2026-07-28` and `2025-11-25` without 2026 misclassification."""

    @get("/inspect-model", mcp_tool="inspect_model", mcp_output_schema=True, sync_to_thread=False)
    def inspect_model(mcp_context: NamedDependency[MCPRequestContext]) -> dict[str, Any]:
        return {"dataModel": mcp_context.a2ui_data_model if mcp_context is not None else None}

    app = Litestar(route_handlers=[inspect_model], plugins=[LitestarMCP()])
    async with AsyncTestClient(app=app) as client:
        modern_resp = await mcp_post_async(
            client,
            "tools/call",
            {"name": "inspect_model", "arguments": {}, "_meta": meta_payload},
        )
        assert modern_resp.status_code == 200
        assert modern_resp.json()["result"]["structuredContent"]["dataModel"] == expected_model

        session_id, _ = await _init_2025_session(client)
        headers_2025 = {"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": session_id}
        legacy_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "inspect_model", "arguments": {}, "_meta": meta_payload},
            },
            headers=headers_2025,
        )
        assert legacy_resp.status_code == 200
        assert legacy_resp.json()["result"]["structuredContent"]["dataModel"] == expected_model
        await client.delete("/mcp", headers=headers_2025)


@pytest.mark.parametrize(
    ("client_caps", "meta", "explicit_caps", "explicit_model", "expected_caps", "expected_model"),
    [
        (None, None, None, None, None, None),
        (
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["c1"]}}},
            {A2UI_RENDERER_DATA_MODEL_META_KEY: {"k": 1}},
            None,
            None,
            {"supportedCatalogIds": ["c1"]},
            {"k": 1},
        ),
        (
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["c1"]}}},
            {A2UI_RENDERER_DATA_MODEL_META_KEY: {"k": 1}},
            {"supportedCatalogIds": ["explicit"]},
            {"k": 2},
            {"supportedCatalogIds": ["explicit"]},
            {"k": 2},
        ),
    ],
    ids=["empty", "extracted_from_caps_and_meta", "explicit_overrides"],
)
def test_mcp_request_context_a2ui_post_init(
    client_caps: dict[str, Any] | None,
    meta: dict[str, Any] | None,
    explicit_caps: dict[str, Any] | None,
    explicit_model: dict[str, Any] | None,
    expected_caps: dict[str, Any] | None,
    expected_model: dict[str, Any] | None,
) -> None:
    """Populate `a2ui_capabilities` and `a2ui_data_model` in `MCPRequestContext.__post_init__`."""
    ctx = MCPRequestContext(
        client_id="client-a2ui",
        owner_id=None,
        client_capabilities=client_caps,
        meta=meta,
        a2ui_capabilities=explicit_caps,
        a2ui_data_model=explicit_model,
    )
    assert ctx.a2ui_capabilities == expected_caps
    assert ctx.a2ui_data_model == expected_model
